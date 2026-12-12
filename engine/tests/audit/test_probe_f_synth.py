import ast
import subprocess
import sys
import textwrap
from engine.analyzer.function_extractor import FunctionExtractor
from engine.generator.unit_test_synthesizer import UnitTestSynthesizer


SAMPLES = [
    ("a_basic", "def a(x: int, y: str = 's'):\n    return f'{x}:{y}'\n"),
    ("b_var_kw", "def b(a: int, *args, flag: bool, **kw):\n    return (a, flag)\n"),
    ("c_pos_kw_untyped", "def c(a, /, b, *, c):\n    return (a, b, c)\n"),
    ("d_kwonly_only", "def d(*, only: int):\n    return only * 2\n"),
    ("e_quoted_list", "def e(x: 'list[int]', y: dict = None):\n    return len(x)\n"),
    ("f_optional", "from typing import Optional\ndef f(x: Optional[int] = None):\n    return x\n"),
    ("k_class", "class K:\n    def m(self, v: int):\n        return v\n    @staticmethod\n    def s(v: int):\n        return v\n    @classmethod\n    def c(cls, v: int):\n        return v\n"),
    ("g_async", "async def g(x: int):\n    return x + 1\n"),
]


def test_F_synthesizer_signature_matrix(tmp_path):
    records = []
    for label, src in SAMPLES:
        mod_file = tmp_path / f"mod_{label}.py"
        mod_file.write_text(textwrap.dedent(src), encoding="utf-8")
        contracts = FunctionExtractor.extract_from_file(str(mod_file), str(tmp_path))
        code = UnitTestSynthesizer.synthesize_suite_for_contracts(
            contracts=contracts,
            module_name=f"mod_{label}",
            repo_root=str(tmp_path),
        )
        ast.parse(code)

        call_lines = [ln.strip() for ln in code.splitlines() if "res = " in ln]
        test_file = tmp_path / f"test_mod_{label}.py"
        test_file.write_text(code, encoding="utf-8")

        if label in ("a_basic", "b_var_kw", "c_pos_kw_untyped", "d_kwonly_only", "e_quoted_list", "f_optional"):
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", str(test_file), "-q", "--tb=short"],
                cwd=str(tmp_path),
                capture_output=True,
                text=True,
                timeout=15,
            )
            exec_status = f"rc={proc.returncode} | {proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else proc.stderr.strip()}"
        else:
            exec_status = "AST-only (class/async)"

        records.append((label, call_lines, exec_status))

    for rec in records:
        print(f"RECORD F {rec[0]}: calls={rec[1]} | exec={rec[2]}")
