"""Testes da varredura de %hi separado do lui no gate de deslocamento (check_shift.py).

Rodar: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "projects" / "JLH-PS2-Recomp" / "tools" / "check_shift.py"
spec = importlib.util.spec_from_file_location("check_shift", TOOL)
check_shift = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_shift)


def line(addr: int, word: int, text: str) -> str:
    raw = word.to_bytes(4, "little").hex().upper()
    return f"    /* {addr - 0x100000:X} {addr:08X} {raw} */  {text}"


def lui(rt, imm):
    return (0x0F << 26) | (rt << 16) | imm


def itype(op, rs, rt, imm):
    return (op << 26) | (rs << 21) | (rt << 16) | (imm & 0xFFFF)


def rtype(rs, rt, rd, funct):
    return (rs << 21) | (rt << 16) | (rd << 11) | funct


V0, V1, A0, S0, T5, SP, RA = 2, 3, 4, 16, 13, 29, 31

ASM = "\n".join([
    "glabel FUN_00200000",
    # caso 1: %hi antes do jr da tabela de saltos, %lo cru dentro de dois cases
    line(0x200000, lui(S0, 0x005D), "lui        $s0, %hi(D_005CDB40)"),
    line(0x200004, rtype(V0, 0, 0, 0x08), "jr         $v0"),
    line(0x200008, 0, "nop"),
    "  jlabel .L0020000C",
    line(0x20000C, itype(0x09, S0, S0, 0xDB40), "addiu      $s0, $s0, %lo(D_005CDB40)"),
    "  jlabel .L00200010",
    line(0x200010, itype(0x23, S0, V1, 0xDB40), "lw         $v1, -0x24C0($s0)"),
    "glabel FUN_00200100",
    # caso 2: %hi copiado para outro registrador e salvo na pilha em volta de uma chamada
    line(0x200100, lui(V0, 0x003B), "lui        $v0, %hi(D_003AEE00)"),
    line(0x200104, rtype(V0, 0, T5, 0x2D), "daddu      $t5, $v0, $zero"),
    line(0x200108, itype(0x1F, SP, T5, 0x30), "sq         $t5, 0x30($sp)"),
    line(0x20010C, (0x03 << 26) | 0x40000, "jal        FUN_00100000"),
    line(0x200110, 0, "nop"),
    line(0x200114, itype(0x1E, SP, T5, 0x30), "lq         $t5, 0x30($sp)"),
    line(0x200118, itype(0x23, T5, V0, 0xEE00), "lw         $v0, -0x1200($t5)"),
    # caso que não conta: $v0 recebeu o retorno de uma chamada, não é mais o %hi
    line(0x20011C, lui(V0, 0x003B), "lui        $v0, %hi(D_003AEE00)"),
    line(0x200120, (0x03 << 26) | 0x40000, "jal        FUN_00100000"),
    line(0x200124, 0, "nop"),
    line(0x200128, itype(0x09, V0, A0, 0xFFF1), "addiu      $a0, $v0, -0xF"),
    "",
    "dlabel D_005CDB40",
    "dlabel D_003AEE00",
])


class ScanSplitHiloTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "000000.s"
        self.path.write_text(ASM, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_finds_uses_after_jump_copy_and_spill(self):
        found = check_shift.scan_split_hilo(self.path)
        raw = {(hi, lo, t) for hi, lo, t in found}
        self.assertIn((0x200000, 0x20000C, 0x005CDB40), raw)  # %lo simbólico no 1º case
        self.assertIn((0x200000, 0x200010, 0x005CDB40), raw)  # %lo cru no 2º case (estado do jr)
        self.assertIn((0x200100, 0x200118, 0x003AEE00), raw)  # cópia + spill + jal

    def test_call_return_value_is_not_a_high_half(self):
        found = check_shift.scan_split_hilo(self.path)
        self.assertFalse(any(lo == 0x200128 for _hi, lo, _t in found))


if __name__ == "__main__":
    unittest.main()
