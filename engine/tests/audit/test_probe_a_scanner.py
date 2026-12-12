import os
import logging
import pytest
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.function_extractor import FunctionExtractor


def _w(p, text="x = 1\n"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_A1_noise_suffixes_case_insensitive(tmp_path):
    for n in ["a.min.js", "B.MIN.JS", "c.Bundle.JS", "d.D.TS", "ok.js", "ok.ts"]:
        _w(tmp_path / n, "export const a = 1;\n")
    names = sorted(sf.relative_path for sf in FileScanner().scan(tmp_path))
    assert names == ["ok.js", "ok.ts"], names


def test_A2_extensions(tmp_path):
    for n in ["a.mjs", "b.cjs", "c.pyi", "d.py", "e.jsx", "f.tsx", "g.java", "h.cpp", "i.html", "j.vue"]:
        _w(tmp_path / n)
    langs = {sf.relative_path: sf.language for sf in FileScanner().scan(tmp_path)}
    print("RECORD A2:", langs)
    assert langs.get("a.mjs") == "JavaScript" and langs.get("b.cjs") == "JavaScript"
    assert "c.pyi" not in langs


def test_A3_oversize_file_is_reported_not_silent(tmp_path, caplog):
    _w(tmp_path / "small.py")
    _w(tmp_path / "huge.py", "x = 1\n" * 400_000)  # ~2.4 MB
    caplog.set_level(logging.DEBUG)
    scanned = FileScanner().scan(tmp_path)
    print("RECORD A3 scanned:", [s.relative_path for s in scanned])
    print("RECORD A3 log lines:", [r.getMessage() for r in caplog.records])
    assert "huge.py" not in [s.relative_path for s in scanned]
    assert any("huge" in r.getMessage() or "size" in r.getMessage().lower() for r in caplog.records), \
        "FINDING: oversize file dropped with no log"


def test_A4_ignored_dirs(tmp_path):
    for d in ["node_modules", ".git", "venv", ".venv", "__pycache__", "dist", "build", "env"]:
        _w(tmp_path / d / "x.py")
    _w(tmp_path / "src" / "ok.py")
    names = [sf.relative_path for sf in FileScanner().scan(tmp_path)]
    print("RECORD A4:", names)
    assert "src/ok.py" in names


def test_A5_symlink_cases(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    _w(outside / "secret.py", "def s(): pass\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    _w(repo / "real.py")
    try:
        (repo / "file_out.py").symlink_to(outside / "secret.py")
        (repo / "dir_out").symlink_to(outside, target_is_directory=True)
        (repo / "file_in.py").symlink_to(repo / "real.py")
        (repo / "loop").symlink_to(repo, target_is_directory=True)
        (repo / "broken.py").symlink_to(repo / "nope.py")
    except OSError:
        pytest.skip("symlinks need privileges; run in Docker")
    names = sorted(sf.relative_path for sf in FileScanner().scan(repo))
    print("RECORD A5:", names)
    assert "file_out.py" not in names and not any(n.startswith("dir_out") for n in names)
    assert "broken.py" not in names


def test_A6_max_files_early_halt(tmp_path, monkeypatch):
    for i in range(4):
        _w(tmp_path / f"r{i}.py")
    _w(tmp_path / "zzz" / "deep" / "never.py")
    visited = []
    real = os.walk

    def spy(*a, **k):
        for r, d, f in real(*a, **k):
            visited.append(str(r))
            yield r, d, f

    monkeypatch.setattr("engine.analyzer.file_scanner.os.walk", spy)
    assert len(FileScanner(max_files=3).scan(tmp_path)) == 3
    assert not any("zzz" in v for v in visited), visited


def test_A7_unreadable_and_weird_files(tmp_path):
    (tmp_path / "bin.py").write_bytes(b"\x00\x01\x02\xff\xfe" * 100)
    (tmp_path / "latin1.py").write_bytes("# caf\xe9\ndef f(): pass\n".encode("latin-1"))
    _w(tmp_path / "ünïcode_名前.py", "def f(): pass\n")
    scanned = FileScanner().scan(tmp_path)  # must not raise
    print("RECORD A7:", [(s.relative_path, s.line_count) for s in scanned])


def test_A8_function_extractor_directory(tmp_path):
    _w(tmp_path / "app" / "svc.py", "def a(x: int) -> int:\n    return x\n")
    _w(tmp_path / "tests" / "test_x.py", "def t(): pass\n")
    _w(tmp_path / "docs" / "d.py", "def d(): pass\n")
    _w(tmp_path / "web" / "x.js", "function j() {}\n")
    for i in range(300):
        _w(tmp_path / "pkg" / f"m{i}.py", f"def f{i}(): pass\n")
    res = FunctionExtractor().extract_from_directory(str(tmp_path))
    names = [getattr(r, "name", None) or getattr(r, "qualified_name", None) for r in res]
    print("RECORD A8 count:", len(res))
    assert "t" not in names and "d" not in names and "j" not in names
    assert "a" in names
    assert len(res) >= 300, "FINDING: silent truncation by FileScanner.max_files default?"
