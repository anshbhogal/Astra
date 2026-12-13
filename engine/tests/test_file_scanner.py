import logging
import os
import pytest
from engine.analyzer.file_scanner import FileScanner, ScanStats
from engine.analyzer.function_extractor import FunctionExtractor, MAX_EXTRACTED_CONTRACTS


def test_file_scanner_halts_walk_and_excludes_noise_files(tmp_path, monkeypatch):
    for i in range(4):
        (tmp_path / f"root_{i}.py").write_text("x = 1\n", encoding="utf-8")

    deep_dir = tmp_path / "zzz_deep" / "nested"
    deep_dir.mkdir(parents=True)
    (deep_dir / "never_visited.py").write_text("y = 2\n", encoding="utf-8")

    (tmp_path / "app.min.js").write_text("function a(){}", encoding="utf-8")
    (tmp_path / "upper.MIN.JS").write_text("function b(){}", encoding="utf-8")
    (tmp_path / "vendor.bundle.js").write_text("function c(){}", encoding="utf-8")
    (tmp_path / "types.d.ts").write_text("export declare function d(): void;", encoding="utf-8")
    (tmp_path / "mod.mjs").write_text("export const ok = () => 1;\n", encoding="utf-8")
    (tmp_path / "mod.cjs").write_text("module.exports = {};\n", encoding="utf-8")

    visited_roots = []
    real_walk = os.walk

    def spy_walk(*args, **kwargs):
        for r, d, f in real_walk(*args, **kwargs):
            visited_roots.append(str(r))
            yield r, d, f

    monkeypatch.setattr("engine.analyzer.file_scanner.os.walk", spy_walk)
    scanned_capped = FileScanner(max_files=3).scan(tmp_path)
    assert len(scanned_capped) == 3
    assert all("zzz_deep" not in r for r in visited_roots)

    monkeypatch.undo()
    scanned_all = FileScanner(max_files=100).scan(tmp_path)
    rel_paths = {sf.relative_path for sf in scanned_all}
    assert "mod.mjs" in rel_paths
    assert "mod.cjs" in rel_paths
    assert "app.min.js" not in rel_paths
    assert "upper.MIN.JS" not in rel_paths
    assert "vendor.bundle.js" not in rel_paths
    assert "types.d.ts" not in rel_paths


def test_file_scanner_and_extractor_block_outside_symlink_and_oversized(tmp_path, tmp_path_factory):
    outside_dir = tmp_path_factory.mktemp("outside")
    outside_file = outside_dir / "outside_secret.py"
    outside_file.write_text("def secret():\n    return 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "small.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "huge.py").write_text("x = 1\n" * 300_000, encoding="utf-8")  # > 1 MB
    try:
        (repo / "bad_link.py").symlink_to(outside_file)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this host (verified in Docker Linux).")

    scanned = FileScanner().scan(repo)
    assert [sf.relative_path for sf in scanned] == ["small.py"]

    contracts = FunctionExtractor.extract_from_directory(str(repo))
    assert [c.qualified_name for c in contracts] == ["ok"]


def test_file_scanner_logs_and_records_scan_stats(tmp_path, tmp_path_factory, caplog):
    outside = tmp_path_factory.mktemp("outside_stats")
    outside_file = outside / "secret.py"
    outside_file.write_text("x = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "huge.py").write_text("x = 1\n" * 300_000, encoding="utf-8")
    (repo / "app.min.js").write_text("function a(){}\n", encoding="utf-8")
    try:
        (repo / "bad_link.py").symlink_to(outside_file)
        (repo / "broken_link.py").symlink_to(repo / "missing.py")
        symlinks_supported = True
    except OSError:
        symlinks_supported = False

    scanner = FileScanner()
    caplog.set_level(logging.WARNING)
    scanned = scanner.scan(repo)

    assert [sf.relative_path for sf in scanned] == ["ok.py"]
    stats = scanner.last_stats
    assert isinstance(stats, ScanStats)
    assert stats.scanned == 1
    assert stats.skipped_size == 1
    assert stats.skipped_ignored_suffix == 1
    assert stats.truncated_by_max_files is False
    if symlinks_supported:
        assert stats.skipped_symlink == 2
        symlink_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "symlink" in r.getMessage().lower()]
        assert len(symlink_warnings) == 2

    size_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "huge.py" in r.getMessage()]
    assert len(size_warnings) == 1

    # Also verify max_files truncation stats + single warning
    (repo / "second.py").write_text("y = 2\n", encoding="utf-8")
    caplog.clear()
    capped_scanner = FileScanner(max_files=1)
    capped = capped_scanner.scan(repo)
    assert len(capped) == 1
    assert capped_scanner.last_stats.truncated_by_max_files is True
    assert any(
        r.levelno == logging.WARNING and "max_files" in r.getMessage().lower()
        for r in caplog.records
    )


def test_file_scanner_symlink_cases(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside_sym")
    (outside / "secret.py").write_text("def secret(): pass\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "real.py").write_text("def real(): pass\n", encoding="utf-8")
    try:
        (repo / "file_out.py").symlink_to(outside / "secret.py")
        (repo / "dir_out").symlink_to(outside, target_is_directory=True)
        (repo / "file_in.py").symlink_to(repo / "real.py")
        (repo / "loop").symlink_to(repo, target_is_directory=True)
        (repo / "broken.py").symlink_to(repo / "nope.py")
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this host (verified in Docker Linux).")

    names = sorted(sf.relative_path for sf in FileScanner().scan(repo))
    assert "real.py" in names
    assert "file_out.py" not in names
    assert not any(n.startswith("dir_out") for n in names)
    assert not any(n.startswith("loop") for n in names)
    assert "broken.py" not in names


def test_file_scanner_and_function_extractor_deterministic_and_log_truncation(tmp_path, caplog):
    tree_a = tmp_path / "tree_a"
    tree_b = tmp_path / "tree_b"
    for root, order in [(tree_a, ["z_dir/z.py", "a_dir/b.py", "a_dir/a.py"]),
                        (tree_b, ["a_dir/a.py", "a_dir/b.py", "z_dir/z.py"])]:
        for rel in order:
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("def fn(x: int) -> int:\n    return x\n", encoding="utf-8")

    order_a = [sf.relative_path for sf in FileScanner().scan(tree_a)]
    order_b = [sf.relative_path for sf in FileScanner().scan(tree_b)]
    assert order_a == ["a_dir/a.py", "a_dir/b.py", "z_dir/z.py"]
    assert order_a == order_b

    # Test deterministic tie-breaker + MAX_EXTRACTED_CONTRACTS truncation log
    assert MAX_EXTRACTED_CONTRACTS == 50
    repo = tmp_path / "many"
    repo.mkdir()
    lines_b = "\n".join(f"def fb_{i:02d}(x: int) -> int:\n    return x + {i}" for i in range(30))
    lines_a = "\n".join(f"def fa_{i:02d}(x: int) -> int:\n    return x + {i}" for i in range(30))
    (repo / "b_mod.py").write_text(lines_b + "\n", encoding="utf-8")
    (repo / "a_mod.py").write_text(lines_a + "\n", encoding="utf-8")

    caplog.set_level(logging.WARNING)
    contracts = FunctionExtractor.extract_from_directory(str(repo))
    assert len(contracts) == 50
    assert [(c.file_path, c.line_number) for c in contracts] == sorted(
        [(c.file_path, c.line_number) for c in contracts]
    )
    # a_mod.py (30 functions) must come strictly before b_mod.py (first 20 functions)
    assert all(c.file_path.endswith("a_mod.py") for c in contracts[:30])
    assert all(c.file_path.endswith("b_mod.py") for c in contracts[30:])
    assert any(
        r.levelno == logging.WARNING and "50" in r.getMessage() and "60" in r.getMessage()
        for r in caplog.records
    )
