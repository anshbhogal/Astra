import os
import pytest
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.function_extractor import FunctionExtractor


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
