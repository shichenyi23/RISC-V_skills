#!/usr/bin/env python3
"""cache_lab.py — RISC-V 缓存实验自动化驱动 (Claude Code Skill)

把"改参数 -> 重新仿真 -> 解析日志 -> 出表/出图"这条重复链路封装成一个 CLI。
所有子命令都直接复用仓库里已有的参数化 RTL (`src/`) 和 testbench (`tb/cache_tb`)，
不重新生成处理器，只做编排、参数覆盖、日志解析和可视化。

子命令:
  sim     编译并运行一次仿真 (nocache / l1 / l2)，解析计数器，输出 JSON
  sweep   遍历 block size × ways × cache 容量的参数组合，汇总成 CSV
  parse   解析一份已有仿真日志为结构化 JSON
  table   把 CSV/JSON 渲染成 Typst 或 Markdown 表格
  plot    把 sweep 的 CSV 画成柱状图 / 折线图 / 命中率热力图

依赖: iverilog + vvp (oss-cad-suite)，Python3，可选 matplotlib/numpy (仅 plot 用)。
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile

# ---------------------------------------------------------------------------
# 仓库定位与测试程序登记表
# ---------------------------------------------------------------------------

# 程序名 -> (testbench 里的 TEST_ID, .mem 相对路径, 默认 MAX_CYCLES)
PROGRAMS = {
    "fib":   (1, "functional_tests/basic_programs/typical_program_test1/typical_program_test1.mem", 200000),
    "call":  (2, "functional_tests/basic_programs/typical_program_test2/typical_program_test2.mem", 200000),
    "vowel": (3, "functional_tests/basic_programs/typical_program_test3/typical_program_test3.mem", 200000),
    "mma":   (4, "functional_tests/matrix_multiplication/mma_ijk.mem", 200000000),
    "mmb":   (5, "functional_tests/matrix_multiplication/mmb_ikj.mem", 200000000),
    "mmc":   (6, "functional_tests/matrix_multiplication/mmc_blocked.mem", 200000000),
    "seq":   (7, "functional_tests/array_access/array_sequential.mem", 500000),
    "rand":  (8, "functional_tests/array_access/array_random.mem", 500000),
}


def find_root(start: str | None = None) -> str:
    """从脚本位置向上找到同时包含 src/memory 和 tb/cache_tb 的工程根目录。"""
    env = os.environ.get("CACHE_LAB_ROOT")
    if env and os.path.isdir(os.path.join(env, "src", "memory")):
        return os.path.abspath(env)
    d = os.path.abspath(start or __file__)
    if os.path.isfile(d):
        d = os.path.dirname(d)
    while True:
        if os.path.isdir(os.path.join(d, "src", "memory")) and \
           os.path.isdir(os.path.join(d, "tb", "cache_tb")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            raise SystemExit("ERROR: 找不到工程根目录 (需包含 src/memory 与 tb/cache_tb)，"
                             "可用 --root 或 CACHE_LAB_ROOT 指定")
        d = parent


def sh(cmd: list[str], cwd: str) -> str:
    """运行命令，失败抛错并打印 stderr。返回 stdout。"""
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        sys.stderr.write(p.stdout)
        sys.stderr.write(p.stderr)
        raise SystemExit(f"ERROR: 命令失败 ({p.returncode}): {' '.join(cmd)}")
    return p.stdout


# ---------------------------------------------------------------------------
# 编译 (iverilog) —— 通过 -P 覆盖 testbench 顶层参数
# ---------------------------------------------------------------------------

def _src_globs(root: str, top: str) -> list[str]:
    import glob
    files = []
    files.append(os.path.join(root, "src", "top", top))
    for sub in ("control", "datapath", "memory"):
        files += sorted(glob.glob(os.path.join(root, "src", sub, "*.v")))
    return files


def build(root: str, build_dir: str, kind: str,
          block: int, ways: int, cache: int) -> str:
    """编译指定形态的仿真，返回 .vvp 路径。kind ∈ {nocache,l1,l2}。"""
    os.makedirs(build_dir, exist_ok=True)
    if kind == "nocache":
        top, tb_mod, tb = "top_nocache.v", "nocache_baseline_tb", "nocache_baseline_tb.v"
        overrides = []
    elif kind == "l1":
        top, tb_mod, tb = "top_l1_cache.v", "cache_program_tb", "cache_program_tb.v"
        overrides = [f"{tb_mod}.L1_BLOCK_BYTES={block}",
                     f"{tb_mod}.L1_WAYS={ways}",
                     f"{tb_mod}.L1_CACHE_BYTES={cache}"]
    elif kind == "l2":
        top, tb_mod, tb = "top_l2_cache.v", "cache_l2_program_tb", "cache_l2_program_tb.v"
        overrides = []  # L2 program tb 使用 localparam，参数固定
    else:
        raise SystemExit(f"未知 kind: {kind}")

    vvp = os.path.join(build_dir, f"{tb_mod}_b{block}_w{ways}_c{cache}.vvp")
    cmd = ["iverilog", "-g2012", "-s", tb_mod, "-o", vvp]
    for ov in overrides:
        cmd += ["-P", ov]
    cmd += _src_globs(root, top)
    cmd.append(os.path.join(root, "tb", "cache_tb", tb))
    sh(cmd, cwd=root)
    return vvp


# ---------------------------------------------------------------------------
# 日志解析
# ---------------------------------------------------------------------------

_KV = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([0-9]+\.[0-9]+|[0-9]+|N/A)")


def parse_log(text: str) -> dict:
    """从仿真输出里抓取所有 key=value，并补算命中率。"""
    d: dict[str, object] = {}
    for line in text.splitlines():
        if not any(tag in line for tag in
                   ("PERF_COUNTERS", "AMAT", "SPEEDUP", "BASELINE_RESULT",
                    "HITRATE", "PARAM_SMOKE")):
            continue
        is_amat = "AMAT" in line
        for k, v in _KV.findall(line):
            # AMAT 行里的 icache/dcache 是平均访存时间，改名避免与命中数混淆
            if is_amat and k in ("icache", "dcache"):
                k = "amat_" + k
            if v == "N/A":
                d[k] = None
            elif "." in v:
                d[k] = float(v)
            else:
                d[k] = int(v)

    def rate(h, m):
        h, m = d.get(h), d.get(m)
        if h is None or m is None or (h + m) == 0:
            return None
        return round(100.0 * h / (h + m), 2)

    if "icache_hits" in d:
        d["icache_hit_rate"] = rate("icache_hits", "icache_misses")
    if "dcache_hits" in d:
        d["dcache_hit_rate"] = rate("dcache_hits", "dcache_misses")
    if "l2_hits" in d:
        d["l2_hit_rate"] = rate("l2_hits", "l2_misses")
    return d


# ---------------------------------------------------------------------------
# sim 子命令
# ---------------------------------------------------------------------------

def run_one(root: str, build_dir: str, kind: str, program: str,
            block: int, ways: int, cache: int,
            max_cycles: int | None, baseline_cycles: int | None) -> dict:
    if program not in PROGRAMS:
        raise SystemExit(f"未知程序 {program}，可选: {', '.join(PROGRAMS)}")
    test_id, mem, default_max = PROGRAMS[program]
    mc = max_cycles or default_max
    vvp = build(root, build_dir, kind, block, ways, cache)
    trace = os.path.join(build_dir, f"{kind}_{program}_trace.log")
    args = ["vvp", vvp, f"+TEST_ID={test_id}", f"+IMEM={mem}",
            f"+TRACE={trace}", f"+MAX_CYCLES={mc}"]
    if kind in ("l1", "l2") and baseline_cycles:
        args.append(f"+BASELINE_CYCLES={baseline_cycles}")
    out = sh(args, cwd=root)
    rec = parse_log(out)
    rec.update(dict(kind=kind, program=program, block=block, ways=ways, cache=cache))
    return rec


def cmd_sim(a):
    root = a.root or find_root()
    bd = a.build_dir or os.path.join(tempfile.gettempdir(), "cache_lab_build")
    baseline = None
    if a.kind in ("l1", "l2") and not a.no_baseline:
        b = run_one(root, bd, "nocache", a.program, a.block, a.ways, a.cache,
                    a.max_cycles, None)
        baseline = b.get("cycles")
    rec = run_one(root, bd, a.kind, a.program, a.block, a.ways, a.cache,
                  a.max_cycles, baseline)
    print(json.dumps(rec, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# sweep 子命令
# ---------------------------------------------------------------------------

def _intlist(s: str) -> list[int]:
    return [int(x) for x in s.split(",") if x.strip()]


def cmd_sweep(a):
    root = a.root or find_root()
    bd = a.build_dir or os.path.join(tempfile.gettempdir(), "cache_lab_build")
    programs = a.programs.split(",")
    blocks, ways_l, caches = _intlist(a.block), _intlist(a.ways), _intlist(a.cache)

    rows: list[dict] = []
    # 每个程序的无缓存基准只跑一次，缓存内复用
    baseline_cache: dict[str, int] = {}
    combos = list(itertools.product(programs, blocks, ways_l, caches))
    for i, (prog, b, w, c) in enumerate(combos, 1):
        sys.stderr.write(f"[{i}/{len(combos)}] {prog} block={b} ways={w} cache={c}\n")
        if prog not in baseline_cache and not a.no_baseline:
            base = run_one(root, bd, "nocache", prog, b, w, c, a.max_cycles, None)
            baseline_cache[prog] = base.get("cycles")
        rec = run_one(root, bd, a.kind, prog, b, w, c, a.max_cycles,
                      baseline_cache.get(prog))
        rows.append(rec)

    fields = ["program", "kind", "cache", "block", "ways", "cycles",
              "baseline_cycles", "speedup",
              "icache_hit_rate", "dcache_hit_rate", "l2_hit_rate",
              "icache_hits", "icache_misses", "dcache_hits", "dcache_misses",
              "mem_accesses"]
    out = a.out or "sweep_results.csv"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    sys.stderr.write(f"\n写入 {out} ({len(rows)} 行)\n")
    print(out)


# ---------------------------------------------------------------------------
# parse 子命令
# ---------------------------------------------------------------------------

def cmd_parse(a):
    text = sys.stdin.read() if a.log == "-" else open(a.log).read()
    print(json.dumps(parse_log(text), indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# table 子命令
# ---------------------------------------------------------------------------

def _load_rows(path: str) -> list[dict]:
    if path.endswith(".json"):
        data = json.load(open(path))
        return data if isinstance(data, list) else [data]
    with open(path) as f:
        return list(csv.DictReader(f))


def cmd_table(a):
    rows = _load_rows(a.csv)
    cols = a.columns.split(",") if a.columns else list(rows[0].keys())
    if a.format == "markdown":
        print("| " + " | ".join(cols) + " |")
        print("| " + " | ".join("---" for _ in cols) + " |")
        for r in rows:
            print("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |")
    else:  # typst
        widths = ", ".join(f"{round(100/len(cols))}%" for _ in cols)
        print("#figure(")
        print("  table(")
        print(f"    columns: ({widths}),")
        print("    align: center, stroke: 0.5pt + gray, inset: 5pt,")
        print("    table.header(" + ", ".join(f"[{c}]" for c in cols) + "),")
        for r in rows:
            print("    " + ", ".join(f"[{r.get(c, '')}]" for c in cols) + ",")
        print("  ),")
        print(f"  caption: [{a.caption}],")
        print(")")


# ---------------------------------------------------------------------------
# plot 子命令
# ---------------------------------------------------------------------------

def cmd_plot(a):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    import numpy as np

    # 自动挑一个支持中文的字体，避免标题出现方块
    have = {f.name for f in fm.fontManager.ttflist}
    for cjk in ("Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei",
                "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "SimHei",
                "Droid Sans Fallback"):
        if cjk in have:
            plt.rcParams["font.sans-serif"] = [cjk]
            plt.rcParams["axes.unicode_minus"] = False
            break

    rows = _load_rows(a.csv)
    out = a.out or f"{a.kind}.png"

    def fnum(r, k):
        v = r.get(k, "")
        try:
            return float(v)
        except (TypeError, ValueError):
            return float("nan")

    if a.kind == "bar":
        labels = [r["program"] for r in rows]
        vals = [fnum(r, a.metric) for r in rows]
        plt.figure(figsize=(8, 4.5))
        plt.bar(labels, vals, color="#4C78A8")
        plt.ylabel(a.metric)
        plt.title(a.title or a.metric)
        plt.xticks(rotation=30, ha="right")
    elif a.kind == "line":
        # 按 ways 分组，x = block，y = metric
        ways = sorted({int(float(r["ways"])) for r in rows})
        plt.figure(figsize=(7, 4.5))
        for w in ways:
            sub = sorted((r for r in rows if int(float(r["ways"])) == w),
                         key=lambda r: float(r["block"]))
            plt.plot([float(r["block"]) for r in sub],
                     [fnum(r, a.metric) for r in sub],
                     marker="o", label=f"{w}-way")
        plt.xlabel("block size (B)")
        plt.ylabel(a.metric)
        plt.title(a.title or a.metric)
        plt.legend()
    elif a.kind == "heatmap":
        # 行 = block size (16B 在上)，列 = 相联度；配色与命中率排版对齐报告图 6/图 7
        blocks = sorted({int(float(r["block"])) for r in rows})
        ways = sorted({int(float(r["ways"])) for r in rows})
        mat = np.full((len(blocks), len(ways)), np.nan)
        for r in rows:
            i = blocks.index(int(float(r["block"])))
            j = ways.index(int(float(r["ways"])))
            mat[i, j] = fnum(r, a.metric)

        is_rate = "rate" in a.metric
        cmap = a.cmap or ("YlGnBu" if is_rate else "YlOrRd")
        fig, ax = plt.subplots(figsize=(6.8, 4.6))
        im = ax.imshow(mat, cmap=cmap, aspect="auto")
        cbar = fig.colorbar(im, ax=ax, label=a.metric)
        if is_rate:
            from matplotlib.ticker import FuncFormatter
            cbar.ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
        ax.set_xticks(range(len(ways)), [f"{w}-way" for w in ways])
        ax.set_yticks(range(len(blocks)), [f"{b}B" for b in blocks])
        for i in range(len(blocks)):
            for j in range(len(ways)):
                if not np.isnan(mat[i, j]):
                    txt = f"{mat[i, j]:.2f}%" if is_rate else f"{mat[i, j]:.0f}"
                    ax.text(j, i, txt, ha="center", va="center",
                            color="black", fontsize=11)
        # 白色单元格边框
        ax.set_xticks(np.arange(-.5, len(ways), 1), minor=True)
        ax.set_yticks(np.arange(-.5, len(blocks), 1), minor=True)
        ax.grid(which="minor", color="white", linewidth=2.5)
        ax.tick_params(which="minor", length=0)
        ax.set_xlabel("associativity")
        ax.set_ylabel("block size")
        ax.set_title(a.title or a.metric)
    else:
        raise SystemExit(f"未知 plot kind: {a.kind}")
    plt.tight_layout()
    plt.savefig(out, dpi=150)
    print(out)


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description="RISC-V 缓存实验自动化 CLI")
    p.add_argument("--root", help="工程根目录 (默认自动探测)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--build-dir", help="iverilog 输出目录 (默认 /tmp)")

    sp = sub.add_parser("sim", help="跑一次仿真并解析")
    common(sp)
    sp.add_argument("--kind", choices=["nocache", "l1", "l2"], default="l1")
    sp.add_argument("--program", default="mmc", help=f"{'/'.join(PROGRAMS)}")
    sp.add_argument("--block", type=int, default=32)
    sp.add_argument("--ways", type=int, default=2)
    sp.add_argument("--cache", type=int, default=8192)
    sp.add_argument("--max-cycles", type=int)
    sp.add_argument("--no-baseline", action="store_true", help="不跑无缓存基准")
    sp.set_defaults(func=cmd_sim)

    sp = sub.add_parser("sweep", help="参数网格扫描")
    common(sp)
    sp.add_argument("--kind", choices=["l1", "l2"], default="l1")
    sp.add_argument("--programs", default="mmc", help="逗号分隔程序集合")
    sp.add_argument("--block", default="16,32,64")
    sp.add_argument("--ways", default="1,2,4")
    sp.add_argument("--cache", default="8192")
    sp.add_argument("--max-cycles", type=int)
    sp.add_argument("--no-baseline", action="store_true")
    sp.add_argument("--out", help="输出 CSV 路径")
    sp.set_defaults(func=cmd_sweep)

    sp = sub.add_parser("parse", help="解析日志为 JSON")
    sp.add_argument("log", help="日志文件路径，或 - 读 stdin")
    sp.set_defaults(func=cmd_parse)

    sp = sub.add_parser("table", help="CSV/JSON -> Typst/Markdown 表格")
    sp.add_argument("csv")
    sp.add_argument("--format", choices=["typst", "markdown"], default="typst")
    sp.add_argument("--columns", help="逗号分隔列名 (默认全部)")
    sp.add_argument("--caption", default="缓存性能数据")
    sp.set_defaults(func=cmd_table)

    sp = sub.add_parser("plot", help="CSV -> 图表 PNG")
    sp.add_argument("csv")
    sp.add_argument("--kind", choices=["bar", "line", "heatmap"], default="heatmap")
    sp.add_argument("--metric", default="dcache_hit_rate")
    sp.add_argument("--cmap", help="matplotlib colormap (热力图默认 YlGnBu)")
    sp.add_argument("--title")
    sp.add_argument("--out")
    sp.set_defaults(func=cmd_plot)

    a = p.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
