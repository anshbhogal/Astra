import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List
from engine.analyzer.models.source_file import SourceFile

logger = logging.getLogger(__name__)


@dataclass
class ScanStats:
    """Summary counters recorded during a FileScanner.scan() run."""

    scanned: int = 0
    skipped_size: int = 0
    skipped_symlink: int = 0
    skipped_ignored_suffix: int = 0
    truncated_by_max_files: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

DEFAULT_IGNORE_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "coverage",
    ".idea",
    ".vscode",
}

IGNORED_FILE_SUFFIXES = (
    ".min.js",
    ".bundle.js",
    ".d.ts",
)

EXTENSION_LANGUAGE_MAP = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".vue": "Vue",
    ".svelte": "Svelte",
    ".astro": "Astro",
    ".html": "HTML",
    ".java": "Java",
    ".cpp": "C++",
    ".cc": "C++",
    ".cxx": "C++",
    ".c": "C",
    ".h": "C/C++ Header",
    ".hpp": "C++ Header",
    ".hxx": "C++ Header",
}


class FileScanner:
    """Safe source file crawler filtering out build artifacts and large files."""

    def __init__(
        self,
        max_files: int = 10000,
        max_file_size_mb: int = 1,
        ignore_dirs: set = None
    ):
        self.max_files = max_files
        self.max_file_size_bytes = max_file_size_mb * 1024 * 1024
        self.ignore_dirs = ignore_dirs or DEFAULT_IGNORE_DIRS
        self.last_stats: ScanStats = ScanStats()

    def scan(self, repository_path: Path) -> List[SourceFile]:
        root_path = Path(repository_path).resolve()
        discovered_files: List[SourceFile] = []
        stats = ScanStats()

        for current_root, dirs, files in os.walk(root_path, followlinks=False):
            if len(discovered_files) >= self.max_files:
                if not stats.truncated_by_max_files:
                    stats.truncated_by_max_files = True
                    logger.warning(
                        "FileScanner truncated scan at max_files=%d under %s",
                        self.max_files,
                        root_path,
                    )
                dirs[:] = []
                break

            # Prune ignored directories in-place and sort for deterministic traversal
            dirs[:] = sorted(
                d for d in dirs if d not in self.ignore_dirs and not d.startswith(".")
            )

            for filename in sorted(files):
                if len(discovered_files) >= self.max_files:
                    if not stats.truncated_by_max_files:
                        stats.truncated_by_max_files = True
                        logger.warning(
                            "FileScanner truncated scan at max_files=%d under %s",
                            self.max_files,
                            root_path,
                        )
                    dirs[:] = []
                    break

                if filename.lower().endswith(IGNORED_FILE_SUFFIXES):
                    stats.skipped_ignored_suffix += 1
                    continue

                file_path = Path(current_root) / filename
                ext = file_path.suffix.lower()

                if ext not in EXTENSION_LANGUAGE_MAP:
                    continue

                if file_path.is_symlink():
                    try:
                        resolved = file_path.resolve()
                        if not resolved.is_relative_to(root_path) or not resolved.exists():
                            stats.skipped_symlink += 1
                            logger.warning("Skipping unsafe or broken symlink: %s", file_path)
                            continue
                    except OSError:
                        stats.skipped_symlink += 1
                        logger.warning("Skipping unreadable symlink: %s", file_path)
                        continue

                try:
                    stat = file_path.stat()
                except OSError:
                    continue

                if stat.st_size > self.max_file_size_bytes:
                    stats.skipped_size += 1
                    logger.warning(
                        "Skipping oversized file (%d bytes > %d bytes limit): %s",
                        stat.st_size,
                        self.max_file_size_bytes,
                        file_path,
                    )
                    continue

                line_count = 0
                try:
                    with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
                        line_count = sum(1 for _ in f)
                except Exception:
                    line_count = 0

                relative_path = str(file_path.relative_to(root_path)).replace("\\", "/")
                language = EXTENSION_LANGUAGE_MAP[ext]

                discovered_files.append(
                    SourceFile(
                        path=str(file_path),
                        relative_path=relative_path,
                        language=language,
                        size_bytes=stat.st_size,
                        line_count=line_count,
                    )
                )
                stats.scanned += 1

        self.last_stats = stats
        return discovered_files
