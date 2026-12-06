"""Testes do gate de propagação (check_propagation.py).

Rodar: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "projects" / "JLH-PS2-Recomp" / "tools" / "check_propagation.py"
spec = importlib.util.spec_from_file_location("check_propagation", TOOL)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def func(name: str, start: int, body: list[str]) -> str:
    lines = [f"nonmatching {name}, 0x{4 * len(body):X}", "", f"glabel {name}"]
    for i, text in enumerate(body):
        addr = start + 4 * i
        text = text.replace("@L", f".L{start + 8:08X}")
        lines.append(f"    /* {addr - 0x100000:X} {addr:08X} 00000000 */  {text}")
    lines.append(f"endlabel {name}")
    return "\n".join(lines)


def body(data: str, callee: str) -> list[str]:
    return [
        f"lui        $v0, %hi({data})",
        f"lw         $a0, %lo({data})($v0)",
        "beqz       $a0, @L",
        f"jal        {callee}",
        " addiu     $a1, $zero, 0x10",
        "jr         $ra",
        " nop",
    ]


C_SRC = "extern int D_00400000;\nvoid FUN_00300000(int, int);\n\nvoid FUN_00200000(void)\n{\n    if (D_00400000) FUN_00300000(D_00400000, 16);\n}\n"


class PropagationGate(unittest.TestCase):
    def run_gate(self, asm: str, c_files: dict[str, str], c_list: str, prop: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.s").write_text(asm, encoding="utf-8")
            for name, text in c_files.items():
                (root / name).write_text(text, encoding="utf-8")
            (root / "functions.tsv").write_text(c_list, encoding="utf-8")
            (root / "propagation.tsv").write_text(prop, encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gate.main(["--asm", str(root / "a.s"), "--c-list", str(root / "functions.tsv"),
                                "--propagation", str(root / "propagation.tsv")])
            return rc, out.getvalue()

    ASM = "\n\n".join([
        func("FUN_00200000", 0x200000, body("D_00400000", "FUN_00300000")),
        func("FUN_00210000", 0x210000, body("D_00400100", "FUN_00300100")),
        func("FUN_00220000", 0x220000, body("D_00400200", "FUN_00300200")[:-1] + [" addiu $v0, $zero, 1"]),
    ])
    LIST = ("FUN_00200000 0x200000 0x20001c FUN_00200000.c\n"
            "FUN_00210000 0x210000 0x21001c FUN_00210000.c\n"
            "FUN_00220000 0x220000 0x22001c FUN_00220000.c\n")

    def derived(self, data: str, callee: str, name: str) -> str:
        return C_SRC.replace("D_00400000", data).replace("FUN_00300000", callee).replace("FUN_00200000", name)

    def test_mechanical_copy_passes(self):
        files = {"FUN_00200000.c": C_SRC, "FUN_00210000.c": self.derived("D_00400100", "FUN_00300100", "FUN_00210000")}
        rc, out = self.run_gate(self.ASM, files, self.LIST, "FUN_00210000 FUN_00200000\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 de 1", out)

    def test_hand_edited_destination_fails(self):
        edited = self.derived("D_00400100", "FUN_00300100", "FUN_00210000").replace("16", "0x10")
        files = {"FUN_00200000.c": C_SRC, "FUN_00210000.c": edited}
        rc, out = self.run_gate(self.ASM, files, self.LIST, "FUN_00210000 FUN_00200000\n")
        self.assertEqual(rc, 1)
        self.assertIn("fonte difere", out)

    def test_different_shape_fails(self):
        files = {"FUN_00200000.c": C_SRC, "FUN_00220000.c": self.derived("D_00400200", "FUN_00300200", "FUN_00220000")}
        rc, out = self.run_gate(self.ASM, files, self.LIST, "FUN_00220000 FUN_00200000\n")
        self.assertEqual(rc, 1)
        self.assertIn("difere da origem", out)

    def test_inconsistent_mapping_fails(self):
        asm = "\n\n".join([
            func("FUN_00200000", 0x200000, body("D_00400000", "FUN_00300000") + ["lw $a1, %lo(D_00400000)($v0)"]),
            func("FUN_00210000", 0x210000, body("D_00400100", "FUN_00300100") + ["lw $a1, %lo(D_00400104)($v0)"]),
        ])
        files = {"FUN_00200000.c": C_SRC, "FUN_00210000.c": self.derived("D_00400100", "FUN_00300100", "FUN_00210000")}
        lst = "FUN_00200000 0x200000 0x200020 FUN_00200000.c\nFUN_00210000 0x210000 0x210020 FUN_00210000.c\n"
        rc, out = self.run_gate(asm, files, lst, "FUN_00210000 FUN_00200000\n")
        self.assertEqual(rc, 1)
        self.assertIn("inconsistente", out)

    def test_chained_source_rejected(self):
        files = {"FUN_00200000.c": C_SRC, "FUN_00210000.c": self.derived("D_00400100", "FUN_00300100", "FUN_00210000")}
        rc, out = self.run_gate(self.ASM, files, self.LIST,
                                "FUN_00210000 FUN_00200000\nFUN_00220000 FUN_00210000\n")
        self.assertEqual(rc, 1)
        self.assertIn("também é destino", out)


if __name__ == "__main__":
    unittest.main()
