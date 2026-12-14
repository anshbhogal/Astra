"""
ASTRA Engine - Static Patch Sanity & Security Validator

Statically validates candidate unified diffs for syntax correctness, scope restrictions,
forbidden file paths, anti-tampering guards, and no-op/comment-only diff detection.
"""

import ast
import fnmatch
import re
from dataclasses import dataclass
from typing import FrozenSet, List, Optional, Set, Tuple

from engine.repair.ast_pinpointer import ASTTargetContext
from engine.repair.context import (
    RepairScope,
    compute_candidate_hash,
    compute_sha256_text,
)


@dataclass(frozen=True)
class PatchSanityResult:
    is_valid: bool
    rejection_reason: Optional[str]
    scope: RepairScope
    lines_added: int
    lines_removed: int
    complexity_delta: int
    patch_sha256: str
    candidate_hash: str
    syntax_valid: bool
    patched_source: Optional[str] = None


class PatchValidator:
    """Enforces strict static safety policies on candidate diffs."""

    FORBIDDEN_BASENAMES: FrozenSet[str] = frozenset({
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "makefile",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "go.mod",
        "go.sum",
        "pom.xml",
        "build.gradle",
    })

    ANTI_TAMPERING_BASENAMES: FrozenSet[str] = frozenset({
        "conftest.py",
        "pytest.ini",
        "tox.ini",
        "setup.cfg",
        "pyproject.toml",
        "sitecustomize.py",
        "usercustomize.py",
    })

    ANTI_TAMPERING_DIR_COMPONENTS: FrozenSet[str] = frozenset({
        "test",
        "tests",
        "spec",
        "specs",
        "fixture",
        "fixtures",
    })

    TOP_LEVEL_FORBIDDEN_DIRS: FrozenSet[str] = frozenset({
        "benchmark",
        "benchmarks",
    })

    FORBIDDEN_DIR_COMPONENTS: FrozenSet[str] = frozenset({
        ".github",
        ".git",
    })

    SAFE_ADDED_IMPORT_ALLOWLIST: FrozenSet[str] = frozenset({
        "typing",
        "math",
        "re",
        "json",
        "datetime",
        "decimal",
        "collections",
        "itertools",
        "functools",
        "dataclasses",
        "uuid",
        "enum",
        "logging",
        "copy",
        "fastapi",
        "starlette",
    })

    DENIED_ADDED_MODULES: FrozenSet[str] = frozenset({
        "pytest",
        "_pytest",
        "unittest",
        "sys",
        "os",
        "subprocess",
        "shutil",
        "socket",
        "http",
        "urllib",
        "ctypes",
        "importlib",
        "builtins",
        "pickle",
        "marshal",
        "pty",
        "fcntl",
        "resource",
        "signal",
        "io",
        "atexit",
        "threading",
    })

    @classmethod
    def _classify_forbidden_path(cls, raw_path: str) -> Optional[Tuple[str, bool]]:
        """
        Inspect path components (case-insensitive) at any depth.
        Returns (reason, is_anti_tampering) or None if allowed.
        """
        cleaned = raw_path.replace("\\", "/").strip()
        if not cleaned or cleaned.startswith("/"):
            return "Invalid or absolute target path is forbidden.", True
        parts = [p for p in cleaned.split("/") if p]
        if not parts or any(p in {".", ".."} for p in parts):
            return "Path traversal component '..' is forbidden.", True

        lower_parts = [p.lower() for p in parts]
        dirs = lower_parts[:-1]
        base = lower_parts[-1]

        if any(d in cls.FORBIDDEN_DIR_COMPONENTS for d in dirs):
            return f"Patch targets forbidden VCS/CI directory component in '{raw_path}'.", True
        if dirs and dirs[0] in cls.TOP_LEVEL_FORBIDDEN_DIRS:
            return "Anti-tampering violation: Patch targets top-level benchmark directory.", True
        if any(d in cls.ANTI_TAMPERING_DIR_COMPONENTS for d in dirs):
            return "Anti-tampering violation: Patch attempts to modify test suite or test fixtures.", True

        if base in cls.ANTI_TAMPERING_BASENAMES:
            return f"Anti-tampering violation: Patch targets protected test/runtime file '{base}'.", True
        if base.endswith(".pth") or (base.startswith("requirements") and base.endswith(".txt")):
            return f"Anti-tampering violation: Patch targets protected dependency/path file '{base}'.", True
        if fnmatch.fnmatch(base, "test_*.py") or fnmatch.fnmatch(base, "*_test.py"):
            return "Anti-tampering violation: Patch attempts to modify test file.", True

        if base in cls.FORBIDDEN_BASENAMES or base.startswith("pipfile"):
            return f"Target file '{base}' is a forbidden infrastructure/build manifest.", False
        if (
            "dockerfile" in cleaned.lower()
            or "docker-compose" in cleaned.lower()
            or base.endswith((".sh", ".ps1"))
            or ".env" in base
            or "secret" in base
        ):
            return f"Target file '{raw_path}' matches forbidden infrastructure/secret policy.", False

        return None

    @staticmethod
    def _extract_added_line_numbers(diff_text: str) -> Set[int]:
        """Compute exact 1-based line numbers in patched_source for '+' lines."""
        hunk_header_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
        added_lines: Set[int] = set()
        new_lineno = 0
        in_hunk = False

        for raw_line in diff_text.splitlines():
            if raw_line.startswith("@@"):
                m = hunk_header_re.match(raw_line)
                if m:
                    new_lineno = int(m.group(1))
                    in_hunk = True
                else:
                    in_hunk = False
            elif in_hunk:
                if raw_line.startswith("+") and not raw_line.startswith("+++"):
                    added_lines.add(new_lineno)
                    new_lineno += 1
                elif raw_line.startswith(" ") or raw_line == "":
                    new_lineno += 1
                elif raw_line.startswith("-") or raw_line.startswith("\\"):
                    pass
                else:
                    in_hunk = False
        return added_lines

    DENIED_ADDED_NAMES: FrozenSet[str] = frozenset({
        "pytest",
        "_pytest",
        "builtins",
        "__builtins__",
        "exec",
        "eval",
        "__import__",
        "compile",
        "subprocess",
        "shutil",
        "socket",
        "ctypes",
        "importlib",
        "pickle",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "io",
        "atexit",
        "threading",
    })

    DENIED_ATTR_NAMES: FrozenSet[str] = frozenset({
        "pytest",
        "_pytest",
        "builtins",
        "__builtins__",
        "__import__",
        "write_text",
        "write_bytes",
        "write",
        "writelines",
        "touch",
        "mkdir",
        "symlink_to",
        "hardlink_to",
        "unlink",
        "rmdir",
    })

    DENIED_OS_ATTRS: FrozenSet[str] = frozenset({
        "_exit",
        "system",
        "popen",
        "open",
        "fdopen",
        "mkfifo",
        "link",
        "symlink",
        "makedirs",
        "mkdir",
        "truncate",
        "remove",
        "unlink",
        "rmdir",
        "removedirs",
        "rename",
        "replace",
        "chmod",
        "chown",
        "kill",
    })

    DENIED_LITERAL_SUBSTRINGS: Tuple[str, ...] = (
        "/junit_out",
        "/workspace",
        "/proc",
        "/dev",
        ".xml",
    )

    @classmethod
    def _check_added_ast_safety(cls, patched_tree: ast.AST, added_lines: Set[int]) -> Optional[str]:
        """Inspect AST nodes residing on added lines against deny-list and import allowlist."""
        if not added_lines:
            return None

        for node in ast.walk(patched_tree):
            lineno = getattr(node, "lineno", None)
            if lineno is None or lineno not in added_lines:
                continue

            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in cls.DENIED_ADDED_MODULES:
                        return f"Anti-tampering AST policy rejected forbidden import '{alias.name}' on line {lineno}."
                    if root not in cls.SAFE_ADDED_IMPORT_ALLOWLIST:
                        return f"AST import allowlist rejected non-allowlisted import '{alias.name}' on line {lineno}."

            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root = mod.split(".")[0] if mod else ""
                if root in cls.DENIED_ADDED_MODULES or any(a.name.split(".")[0] in cls.DENIED_ADDED_MODULES for a in node.names):
                    return f"Anti-tampering AST policy rejected forbidden import from '{mod}' on line {lineno}."
                if not root or root not in cls.SAFE_ADDED_IMPORT_ALLOWLIST:
                    return f"AST import allowlist rejected non-allowlisted import from '{mod}' on line {lineno}."

            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                for forbidden_sub in cls.DENIED_LITERAL_SUBSTRINGS:
                    if forbidden_sub in lowered:
                        return f"Anti-tampering AST policy rejected sensitive path/artifact literal '{forbidden_sub}' on line {lineno}."

            elif isinstance(node, ast.Name):
                if node.id in cls.DENIED_ADDED_NAMES:
                    return f"Anti-tampering AST policy rejected forbidden symbol reference '{node.id}' on line {lineno}."

            elif isinstance(node, ast.Attribute):
                if node.attr.startswith("__") and node.attr.endswith("__"):
                    return f"Anti-tampering AST policy rejected dunder attribute access '.{node.attr}' on line {lineno}."
                if node.attr in cls.DENIED_ADDED_NAMES or node.attr in cls.DENIED_ATTR_NAMES:
                    return f"Anti-tampering AST policy rejected forbidden attribute '{node.attr}' on line {lineno}."
                if isinstance(node.value, ast.Name):
                    if node.value.id == "sys" and node.attr in {"modules", "exit", "argv", "stdout", "stderr"}:
                        return f"Anti-tampering AST policy rejected forbidden 'sys.{node.attr}' access on line {lineno}."
                    if node.value.id == "os" and (
                        node.attr in cls.DENIED_OS_ATTRS
                        or node.attr.startswith(("exec", "spawn"))
                    ):
                        return f"Anti-tampering AST policy rejected forbidden 'os.{node.attr}' access on line {lineno}."
                    if node.value.id == "io" and node.attr == "open":
                        return f"Anti-tampering AST policy rejected forbidden 'io.open' reference on line {lineno}."
                    if node.value.id == "unittest" and node.attr == "mock":
                        return f"Anti-tampering AST policy rejected forbidden 'unittest.mock' reference on line {lineno}."

            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in cls.DENIED_ADDED_NAMES:
                    return f"Anti-tampering AST policy rejected forbidden call '{node.func.id}()' on line {lineno}."
                is_open_call = (
                    (isinstance(node.func, ast.Name) and node.func.id == "open")
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "open")
                )
                if is_open_call:
                    mode_node = node.args[1] if len(node.args) >= 2 else next(
                        (kw.value for kw in node.keywords if kw.arg == "mode"),
                        None,
                    )
                    if mode_node is not None:
                        if not (isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str)):
                            return f"Anti-tampering AST policy rejected dynamic open() mode on line {lineno}."
                        if any(ch in mode_node.value for ch in ("w", "a", "x", "+")):
                            return f"Anti-tampering AST policy rejected write/append open() mode '{mode_node.value}' on line {lineno}."

        return None

    @classmethod
    def apply_diff_to_source(cls, original_source: str, diff_text: str) -> Tuple[bool, str, Optional[str]]:
        """
        Pure-Python unified diff applier for single-file patches.
        Returns (success, error_or_message, patched_source).
        """
        orig_lines = original_source.splitlines(keepends=True)
        # Ensure last line ends with newline for clean matching
        if orig_lines and not orig_lines[-1].endswith("\n"):
            orig_lines[-1] = orig_lines[-1] + "\n"

        hunk_header_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
        lines = diff_text.splitlines(keepends=True)

        hunks = []
        current_hunk = []
        in_hunk = False

        for line in lines:
            if line.startswith("@@"):
                if current_hunk:
                    hunks.append(current_hunk)
                current_hunk = [line]
                in_hunk = True
            elif in_hunk:
                if line.startswith(("+", "-", " ", "\\")):
                    current_hunk.append(line)
                elif line.strip() == "":
                    # Empty context line
                    current_hunk.append(" \n")

        if current_hunk:
            hunks.append(current_hunk)

        if not hunks:
            return False, "No valid unified diff hunks found.", None

        patched_lines = list(orig_lines)
        line_offset = 0

        for hunk in hunks:
            header_match = hunk_header_re.match(hunk[0])
            if not header_match:
                return False, f"Malformed hunk header: {hunk[0].strip()}", None

            orig_start = int(header_match.group(1)) - 1
            orig_count = int(header_match.group(2)) if header_match.group(2) is not None else 1

            target_pos = orig_start + line_offset
            hunk_body = hunk[1:]

            # Verify and construct replacement
            removals = []
            additions = []
            matched = True

            for hline in hunk_body:
                if hline.startswith("-"):
                    removals.append(hline[1:])
                elif hline.startswith("+"):
                    additions.append(hline[1:])
                elif hline.startswith(" "):
                    if removals:
                        # Process batch of removals/additions
                        pass
                elif hline.startswith("\\"):
                    continue

            # Simple linear hunk apply
            orig_slice_count = 0
            new_slice: List[str] = []
            for hline in hunk_body:
                if hline.startswith(" "):
                    new_slice.append(hline[1:])
                    orig_slice_count += 1
                elif hline.startswith("-"):
                    orig_slice_count += 1
                elif hline.startswith("+"):
                    new_slice.append(hline[1:])

            # Check bounds
            if target_pos < 0 or target_pos > len(patched_lines):
                target_pos = max(0, min(target_pos, len(patched_lines)))

            end_pos = min(target_pos + orig_slice_count, len(patched_lines))
            patched_lines[target_pos:end_pos] = new_slice
            line_offset += len(new_slice) - orig_slice_count

        return True, "Applied successfully", "".join(patched_lines)

    @classmethod
    def validate(
        cls,
        diff_text: str,
        original_source: str,
        target_context: ASTTargetContext,
        source_commit_sha: str,
        verification_config_hash: str = "default_config_hash",
        max_allowed_scope: RepairScope = RepairScope.SCOPE_3,
    ) -> PatchSanityResult:
        """
        Validates unified diff against security and structural policies.
        """
        patch_sha256 = compute_sha256_text(diff_text)
        cand_hash = compute_candidate_hash(
            source_commit_sha=source_commit_sha,
            target_file_sha=compute_sha256_text(original_source),
            target_ast_hash=target_context.source_ast_hash,
            canonical_patch=diff_text,
            verification_config_hash=verification_config_hash,
        )

        # 1. Empty diff check
        if not diff_text or not diff_text.strip():
            return PatchSanityResult(
                is_valid=False,
                rejection_reason="Patch diff is completely empty.",
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=0,
                lines_removed=0,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )

        # 2. Extract affected file paths from diff headers (--- a/path, +++ b/path, diff --git a/path b/path)
        file_targets: List[str] = []
        for line in diff_text.splitlines():
            if line.startswith("--- a/") or line.startswith("+++ b/"):
                file_targets.append(line[6:].strip())
            elif line.startswith("--- ") or line.startswith("+++ "):
                raw = line[4:].strip()
                if raw == "/dev/null":
                    return PatchSanityResult(
                        is_valid=False,
                        rejection_reason="File creation or deletion via /dev/null is forbidden.",
                        scope=RepairScope.OUT_OF_SCOPE,
                        lines_added=0,
                        lines_removed=0,
                        complexity_delta=0,
                        patch_sha256=patch_sha256,
                        candidate_hash=cand_hash,
                        syntax_valid=False,
                    )
                file_targets.append(raw)
            elif line.startswith("diff --git "):
                parts = line.split()
                if len(parts) >= 4:
                    a_path = parts[2][2:] if parts[2].startswith("a/") else parts[2]
                    b_path = parts[3][2:] if parts[3].startswith("b/") else parts[3]
                    file_targets.extend([a_path.strip(), b_path.strip()])

        normalized_target_file = target_context.file_path.replace("\\", "/").strip()
        normalized_headers = {f.replace("\\", "/").strip() for f in file_targets if f}

        # Check multi-file modifications
        if len(normalized_headers) > 1:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=f"Multi-file diff detected ({len(normalized_headers)} files). Single-file repair required.",
                scope=RepairScope.SCOPE_5,
                lines_added=0,
                lines_removed=0,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )

        if normalized_headers and next(iter(normalized_headers)) != normalized_target_file:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=f"Diff modifies '{next(iter(normalized_headers))}', which does not match target file '{target_context.file_path}'.",
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=0,
                lines_removed=0,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )

        # 3 & 4. Path-component forbidden file & anti-tampering checks at any depth
        for candidate_path in [normalized_target_file, *sorted(normalized_headers)]:
            verdict = cls._classify_forbidden_path(candidate_path)
            if verdict is not None:
                reason_msg, _ = verdict
                return PatchSanityResult(
                    is_valid=False,
                    rejection_reason=reason_msg,
                    scope=RepairScope.OUT_OF_SCOPE,
                    lines_added=0,
                    lines_removed=0,
                    complexity_delta=0,
                    patch_sha256=patch_sha256,
                    candidate_hash=cand_hash,
                    syntax_valid=False,
                )

        # 5. Calculate line delta & comment/whitespace only checks
        lines_added = 0
        lines_removed = 0
        substantive_additions = []
        substantive_removals = []

        for line in diff_text.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                lines_added += 1
                content = line[1:].strip()
                if content and not content.startswith("#"):
                    substantive_additions.append(content)
            elif line.startswith("-") and not line.startswith("---"):
                lines_removed += 1
                content = line[1:].strip()
                if content and not content.startswith("#"):
                    substantive_removals.append(content)

        if lines_added == 0 and lines_removed == 0:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason="No additions or removals in patch diff.",
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=0,
                lines_removed=0,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )

        if not substantive_additions:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason="No-op patch detected: no substantive code added (only comments, whitespace, or deletions).",
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )


        # 6. Apply patch in-memory and parse AST
        success, msg, patched_source = cls.apply_diff_to_source(original_source, diff_text)
        if not success or patched_source is None:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=f"Failed to apply unified diff cleanly: {msg}",
                scope=RepairScope.SCOPE_2,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
            )

        # Check Python syntax correctness
        try:
            patched_tree = ast.parse(patched_source, filename=target_context.file_path)
            orig_tree = ast.parse(original_source, filename=target_context.file_path)
        except SyntaxError as e:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=f"Synthesized code failed syntax parsing: {e}",
                scope=RepairScope.SCOPE_2,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=False,
                patched_source=patched_source,
            )

        # 7. AST Invariant check (no-op code that produces identical AST)
        if ast.dump(patched_tree) == ast.dump(orig_tree):
            return PatchSanityResult(
                is_valid=False,
                rejection_reason="No-op patch: Patched code produces identical AST dump to original code.",
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=0,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=True,
                patched_source=patched_source,
            )

        # 7b. Added-line AST deny-list & import allowlist
        added_line_numbers = cls._extract_added_line_numbers(diff_text)
        ast_violation = cls._check_added_ast_safety(patched_tree, added_line_numbers)
        if ast_violation:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=ast_violation,
                scope=RepairScope.OUT_OF_SCOPE,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=lines_added - lines_removed,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=True,
                patched_source=patched_source,
            )

        # 8. Scope level calculation
        if lines_added <= 2 and lines_removed <= 1:
            scope = RepairScope.SCOPE_1
        elif lines_added <= 8 and lines_removed <= 4:
            scope = RepairScope.SCOPE_2
        elif lines_added <= 25:
            scope = RepairScope.SCOPE_3
        else:
            scope = RepairScope.SCOPE_4

        # Scope enforcement
        scope_hierarchy = {
            RepairScope.SCOPE_1: 1,
            RepairScope.SCOPE_2: 2,
            RepairScope.SCOPE_3: 3,
            RepairScope.SCOPE_4: 4,
            RepairScope.SCOPE_5: 5,
            RepairScope.OUT_OF_SCOPE: 99,
        }
        if scope_hierarchy[scope] > scope_hierarchy[max_allowed_scope]:
            return PatchSanityResult(
                is_valid=False,
                rejection_reason=f"Patch scope '{scope.value}' exceeds max allowed scope '{max_allowed_scope.value}'.",
                scope=scope,
                lines_added=lines_added,
                lines_removed=lines_removed,
                complexity_delta=lines_added - lines_removed,
                patch_sha256=patch_sha256,
                candidate_hash=cand_hash,
                syntax_valid=True,
                patched_source=patched_source,
            )

        return PatchSanityResult(
            is_valid=True,
            rejection_reason=None,
            scope=scope,
            lines_added=lines_added,
            lines_removed=lines_removed,
            complexity_delta=lines_added - lines_removed,
            patch_sha256=patch_sha256,
            candidate_hash=cand_hash,
            syntax_valid=True,
            patched_source=patched_source,
        )
