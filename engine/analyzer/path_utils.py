import logging
import os
from pathlib import Path
from typing import Optional, Union

logger = logging.getLogger(__name__)


def normalize_path_key(path_str: str) -> str:
    """Normalize a path string into a case- and separator-consistent lookup key."""
    return os.path.normcase(path_str.replace("\\", "/").strip("/"))


def safe_read_text(
    file_path: Union[str, Path],
    root_dir: Optional[Union[str, Path]] = None,
    *,
    max_bytes: int = 1_000_000,
    strip_bom: bool = False,
) -> Optional[str]:
    """Safely read a regular file within root_dir without following escaping symlinks or exceeding max_bytes."""
    try:
        target = Path(file_path)
        if root_dir is not None:
            root_resolved = Path(root_dir).resolve()
            # Walk components inside root to ensure no intermediate or leaf symlink escapes
            try:
                rel = target.relative_to(root_dir) if target.is_absolute() and not target.is_symlink() else target
            except ValueError:
                rel = None
            if target.is_symlink():
                resolved_sym = target.resolve()
                if not resolved_sym.is_relative_to(root_resolved):
                    logger.warning("Refusing symlink escaping repository root: %s", file_path)
                    return None
                # Also reject symlinks to files even if inside root when strict manifest check applies
                return None
            resolved = target.resolve()
            if not resolved.is_relative_to(root_resolved):
                logger.warning("Refusing path outside repository root: %s", file_path)
                return None
            if rel is not None and not rel.is_absolute():
                cur = Path(root_dir)
                for part in rel.parts:
                    cur = cur / part
                    if cur.is_symlink():
                        if not cur.resolve().is_relative_to(root_resolved):
                            logger.warning("Refusing symlink component escaping root: %s", cur)
                            return None
        else:
            if target.is_symlink():
                logger.warning("Refusing symlink read: %s", file_path)
                return None
            resolved = target.resolve()

        if not resolved.is_file():
            return None
        if resolved.stat().st_size > max_bytes:
            logger.warning("Skipping %s: exceeds max_bytes=%d.", file_path, max_bytes)
            return None

        encoding = "utf-8-sig" if strip_bom else "utf-8"
        text = resolved.read_text(encoding=encoding, errors="replace")
        return text.lstrip("\ufeff") if strip_bom else text
    except OSError:
        return None
