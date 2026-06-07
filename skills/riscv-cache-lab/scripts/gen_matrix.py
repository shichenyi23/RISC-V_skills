#!/usr/bin/env python3
"""gen_matrix.py — 参数化生成矩阵乘法测试程序 (汇编 + .mem)

满足实验要求 6.1 的"测试程序自动生成"：根据用户指定的循环顺序 (MMA/MMB/MMC)
和分块大小，自动产出 RV32I 汇编源码，并调用 GNU 工具链汇编成 testbench 可直接
$readmemh 的 .mem 机器码。

数据布局与 tb/cache_tb/cache_program_tb.v 保持一致 (固定 N=32)：
  A base 0x1000, B base 0x2000, C base 0x3000, 输出 base 0x0700, 行 stride 128B。
乘法用循环加法子例程模拟 (RV32I 无 mul)。

用法:
  python3 gen_matrix.py --variant mmc --block 16 --out mmc_b16.S [--mem]
  python3 gen_matrix.py --variant mma --out mma.S --mem
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

N = 32
ROW_STRIDE = N * 4  # 128 字节

HEADER = """# 自动生成: {variant} (loop order {order}{blk}), N={n}
# 由 .claude/skills/riscv-cache-lab/scripts/gen_matrix.py 生成。
# 数据布局: A=0x1000 B=0x2000 C=0x3000 out=0x0700 row stride={stride}B
#   DM[0x0700]=checksum  DM[0x0714]=N  DM[0x0718]=version id
        .option norvc
        .text
        .globl _start
_start:
        lui  x5, 0x1            # A base
        lui  x6, 0x2            # B base
        lui  x7, 0x3            # C base
        addi x8, x0, 0x700      # out base
        addi x9, x0, {n}        # N
        addi x10, x0, {stride}  # row stride bytes
        addi x28, x0, 0         # checksum
"""

# 乘法子例程：x24 = x22 * x23 (用 x23 次循环加法)，破坏 x24,x25
MUL = """mul_{tag}:
        add  x24, x0, x0
        add  x25, x23, x0
mul_{tag}_loop:
        beq  x25, x0, mul_{tag}_done
        add  x24, x24, x22
        addi x25, x25, -1
        beq  x0, x0, mul_{tag}_loop
mul_{tag}_done:
"""

# 结束：写 checksum、若干采样点、N、version
FOOTER = """done:
        sw   x28, 0(x8)         # checksum
        lw   x29, 0(x7)
        sw   x29, 4(x8)         # C[0][0]
        lw   x29, 4(x7)
        sw   x29, 8(x8)         # C[0][1]
        lw   x29, {stride}(x7)
        sw   x29, 12(x8)        # C[1][0]
        lui  x30, 0x4
        addi x30, x30, -4
        lw   x29, 0(x30)
        sw   x29, 16(x8)        # C[31][31]
        sw   x9, 20(x8)         # N
        addi x29, x0, {ver}
        sw   x29, 24(x8)        # version id
        addi x31, x0, {ver}     # completion code: testbench waits x31==test_id
halt:
        beq  x0, x0, halt
"""


def gen_ijk(order: str, ver: int) -> str:
    """生成 MMA(i,j,k) 或 MMB(i,k,j) 的循环体。"""
    s = [HEADER.format(variant=order.upper(), order=order, blk="", n=N,
                       stride=ROW_STRIDE)]
    if order == "ijk":
        s.append("""        addi x11, x0, 0        # i
i_loop:
        bge  x11, x9, done
        slli x14, x11, 7
        add  x15, x5, x14      # &A[i][0]
        add  x16, x7, x14      # &C[i][0]
        addi x12, x0, 0        # j
j_loop:
        bge  x12, x9, next_i
        slli x17, x12, 2
        add  x18, x16, x17     # &C[i][j]
        add  x19, x6, x17      # &B[0][j]
        add  x20, x15, x0      # &A[i][0]
        add  x21, x0, x0       # sum
        addi x13, x0, 0        # k
k_loop:
        bge  x13, x9, k_done
        lw   x22, 0(x20)       # A[i][k]
        lw   x23, 0(x19)       # B[k][j]
""")
        s.append("        " + MUL.format(tag="ijk").replace("\n", "\n        ").rstrip() + "\n")
        s.append("""        add  x21, x21, x24
        addi x20, x20, 4
        add  x19, x19, x10
        addi x13, x13, 1
        beq  x0, x0, k_loop
k_done:
        sw   x21, 0(x18)
        add  x28, x28, x21
        addi x12, x12, 1
        beq  x0, x0, j_loop
next_i:
        addi x11, x11, 1
        beq  x0, x0, i_loop
""")
    else:  # ikj —— 先清零 C，再以 A[i][k]*B[k][j] 累加到 C[i][j]
        s.append("""        addi x11, x0, 0        # i (clear C)
clr_i:
        bge  x11, x9, clr_done
        slli x14, x11, 7
        add  x16, x7, x14
        addi x12, x0, 0
clr_j:
        bge  x12, x9, clr_ni
        slli x17, x12, 2
        add  x18, x16, x17
        sw   x0, 0(x18)
        addi x12, x12, 1
        beq  x0, x0, clr_j
clr_ni:
        addi x11, x11, 1
        beq  x0, x0, clr_i
clr_done:
        addi x11, x0, 0        # i
ik_i:
        bge  x11, x9, sum_all
        slli x14, x11, 7
        add  x15, x5, x14      # &A[i][0]
        add  x16, x7, x14      # &C[i][0]
        addi x13, x0, 0        # k
ik_k:
        bge  x13, x9, ik_ni
        slli x26, x13, 2
        add  x20, x15, x26     # &A[i][k]
        lw   x22, 0(x20)       # A[i][k]
        slli x27, x13, 7
        add  x19, x6, x27      # &B[k][0]
        addi x12, x0, 0        # j
ik_j:
        bge  x12, x9, ik_nk
        slli x17, x12, 2
        add  x18, x16, x17     # &C[i][j]
        add  x3,  x19, x17     # &B[k][j]
        lw   x23, 0(x3)        # B[k][j]
""")
        s.append("        " + MUL.format(tag="ikj").replace("\n", "\n        ").rstrip() + "\n")
        s.append("""        lw   x21, 0(x18)
        add  x21, x21, x24
        sw   x21, 0(x18)
        addi x12, x12, 1
        beq  x0, x0, ik_j
ik_nk:
        addi x13, x13, 1
        beq  x0, x0, ik_k
ik_ni:
        addi x11, x11, 1
        beq  x0, x0, ik_i
sum_all:
        addi x11, x0, 0
sa_i:
        bge  x11, x9, done
        slli x14, x11, 7
        add  x16, x7, x14
        addi x12, x0, 0
sa_j:
        bge  x12, x9, sa_ni
        slli x17, x12, 2
        add  x18, x16, x17
        lw   x21, 0(x18)
        add  x28, x28, x21
        addi x12, x12, 1
        beq  x0, x0, sa_j
sa_ni:
        addi x11, x11, 1
        beq  x0, x0, sa_i
""")
    s.append(FOOTER.format(stride=ROW_STRIDE, ver=ver))
    return "".join(s)


def gen_mmc(block: int, ver: int) -> str:
    """生成分块矩阵乘法 (i,k,j 内核 + ii,kk,jj 外层分块)，块大小 block。"""
    s = [HEADER.format(variant="MMC", order="blocked", blk=f", block={block}",
                       n=N, stride=ROW_STRIDE)]
    s.append(f"        addi x4, x0, {block}   # block size\n")
    # 先清零 C
    s.append("""        addi x11, x0, 0
mc_clr_i:
        bge  x11, x9, mc_clr_done
        slli x14, x11, 7
        add  x16, x7, x14
        addi x12, x0, 0
mc_clr_j:
        bge  x12, x9, mc_clr_ni
        slli x17, x12, 2
        add  x18, x16, x17
        sw   x0, 0(x18)
        addi x12, x12, 1
        beq  x0, x0, mc_clr_j
mc_clr_ni:
        addi x11, x11, 1
        beq  x0, x0, mc_clr_i
mc_clr_done:
        addi x1, x0, 0         # ii
bii:
        bge  x1, x9, mc_sum
        add  x2, x1, x4        # ii_end = ii + BS
        addi x13, x0, 0        # kk
bkk:
        bge  x13, x9, bii_n
        add  x30, x13, x4      # kk_end
        addi x12, x0, 0        # jj
bjj:
        bge  x12, x9, bkk_n
        add  x31, x12, x4      # jj_end
        add  x11, x1, x0       # i = ii
ti:
        bge  x11, x2, bjj_n
        slli x14, x11, 7
        add  x15, x5, x14      # &A[i][0]
        add  x16, x7, x14      # &C[i][0]
        add  x26, x13, x0      # k = kk
tk:
        bge  x26, x30, ti_n
        slli x27, x26, 2
        add  x20, x15, x27
        lw   x22, 0(x20)       # A[i][k]
        slli x29, x26, 7
        add  x19, x6, x29      # &B[k][0]
        add  x10, x12, x0      # j = jj
tj:
        bge  x10, x31, tk_n
        slli x17, x10, 2
        add  x18, x16, x17     # &C[i][j]
        add  x3,  x19, x17     # &B[k][j]
        lw   x23, 0(x3)        # B[k][j]
""")
    s.append("        " + MUL.format(tag="mmc").replace("\n", "\n        ").rstrip() + "\n")
    s.append("""        lw   x21, 0(x18)
        add  x21, x21, x24
        sw   x21, 0(x18)
        addi x10, x10, 1
        beq  x0, x0, tj
tk_n:
        addi x26, x26, 1
        beq  x0, x0, tk
ti_n:
        addi x11, x11, 1
        beq  x0, x0, ti
bjj_n:
        add  x12, x12, x4
        beq  x0, x0, bjj
bkk_n:
        add  x13, x13, x4
        beq  x0, x0, bkk
bii_n:
        add  x1, x1, x4
        beq  x0, x0, bii
mc_sum:
        addi x11, x0, 0        # checksum pass uses x9=N still
        addi x12, x0, 0
        slli x14, x0, 0
mc_sa_i:
        bge  x11, x9, done
        slli x14, x11, 7
        add  x16, x7, x14
        addi x12, x0, 0
mc_sa_j:
        bge  x12, x9, mc_sa_ni
        slli x17, x12, 2
        add  x18, x16, x17
        lw   x21, 0(x18)
        add  x28, x28, x21
        addi x12, x12, 1
        beq  x0, x0, mc_sa_j
mc_sa_ni:
        addi x11, x11, 1
        beq  x0, x0, mc_sa_i
""")
    s.append(FOOTER.format(stride=ROW_STRIDE, ver=ver))
    return "".join(s)


def assemble(asm_path: str, mem_path: str):
    """用 riscv64-unknown-elf 工具链把 .S 汇编成 .mem (与 assemble.sh 一致)。"""
    tmp = mem_path + ".tmp"
    obj, binf = tmp + ".o", tmp + ".bin"
    subprocess.run(["riscv64-unknown-elf-as", "-march=rv32i", "-mabi=ilp32",
                    "-mno-relax", "-o", obj, asm_path], check=True)
    subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", "-j", ".text",
                    obj, binf], check=True)
    words = subprocess.run(["od", "-An", "-tx4", "-v", binf],
                           check=True, capture_output=True, text=True).stdout
    with open(mem_path, "w") as f:
        for tok in words.split():
            f.write(tok + "\n")
        f.write("@000003ff\n00000013\n")
    for x in (obj, binf):
        try:
            os.remove(x)
        except OSError:
            pass


def main(argv=None):
    p = argparse.ArgumentParser(description="参数化生成矩阵乘法测试程序")
    p.add_argument("--variant", choices=["mma", "mmb", "mmc"], required=True)
    p.add_argument("--block", type=int, default=16, help="MMC 分块大小 (仅 mmc)")
    p.add_argument("--out", required=True, help="输出 .S 路径")
    p.add_argument("--mem", action="store_true", help="同时汇编出 .mem")
    a = p.parse_args(argv)

    if a.variant == "mma":
        asm = gen_ijk("ijk", ver=4)
    elif a.variant == "mmb":
        asm = gen_ijk("ikj", ver=5)
    else:
        asm = gen_mmc(a.block, ver=6)

    with open(a.out, "w") as f:
        f.write(asm)
    sys.stderr.write(f"写入汇编 {a.out}\n")

    if a.mem:
        mem = os.path.splitext(a.out)[0] + ".mem"
        assemble(a.out, mem)
        sys.stderr.write(f"写入机器码 {mem}\n")
        print(mem)
    else:
        print(a.out)


if __name__ == "__main__":
    main()
