import os


def normalize_path_key(path_str: str) -> str:
    """Normalize a path string into a case- and separator-consistent lookup key."""
    return os.path.normcase(path_str.replace("\\", "/").strip("/"))
