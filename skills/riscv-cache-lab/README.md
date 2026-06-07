# riscv-cache-lab — RISC-V 流水线处理器缓存实验自动化 Skill

一个 Claude Code 风格的 Skill，用于**在四级流水线 RISC-V (RV32I) 处理器上集成缓存层次并完成性能评估实验**。它既是给 Agent 看的设计指导（`SKILL.md`），也是一套可独立运行的命令行工具（`scripts/`），把实验里最重复的几件事自动化：

1. **参数化缓存配置仿真** —— 用 `iverilog -P` 覆盖 testbench 顶层参数，无需手改 RTL 即可换 block 大小 / 相联度 / 容量。
2. **测试程序自动生成** —— 按循环顺序 (MMA/MMB/MMC) 和分块大小生成 RV32I 汇编并汇编成 `.mem`。
3. **仿真自动化 + 日志解析** —— 一条命令编译、运行、解析计数器，输出结构化 JSON（含命中率、AMAT、加速比）。
4. **参数探索工作流** —— `block × ways × capacity` 全组合扫描，汇总 CSV，并生成柱状图 / 折线图 / 命中率热力图、Typst/Markdown 表格。

> 覆盖了实验题目 6.1 列出的全部四项可选自动化功能。

## 目录结构

```
.claude/skills/riscv-cache-lab/
├── SKILL.md            # Skill 定义 + 缓存设计指导 + CLI 速查 (供 Agent 读取)
├── README.md           # 本文件：人读的使用说明
└── scripts/
    ├── cache_lab.py    # 主 CLI: sim / sweep / parse / table / plot
    └── gen_matrix.py   # 矩阵乘法测试程序生成器 (汇编 + .mem)
```

## 依赖

| 功能 | 依赖 |
|------|------|
| `sim` / `sweep` / `parse` / `table` | Python 3.8+，`iverilog` + `vvp`（oss-cad-suite） |
| `plot` | 额外需要 `matplotlib`、`numpy` |
| `gen_matrix.py --mem` | `riscv64-unknown-elf-as` / `objcopy`、`od`（GNU binutils） |

工程根目录自动探测：脚本向上查找同时包含 `src/memory/` 与 `tb/cache_tb/` 的目录。也可用 `--root <path>` 或环境变量 `CACHE_LAB_ROOT` 显式指定。

## 快速开始

```bash
cd <仓库根>
SK=.claude/skills/riscv-cache-lab/scripts

# 1) 跑一次 L1 缓存仿真（自动先跑无缓存基准并算加速比）
python3 $SK/cache_lab.py sim --kind l1 --program mmc --block 32 --ways 2

# 2) block × ways 参数扫描 → CSV
python3 $SK/cache_lab.py sweep --programs mmc,seq,rand \
    --block 16,32,64 --ways 1,2,4 --out /tmp/sweep.csv

# 3) 命中率热力图
python3 $SK/cache_lab.py plot /tmp/sweep.csv --kind heatmap \
    --metric dcache_hit_rate --out report/figures/mmc_heatmap.png

# 4) 生成可贴进报告的 Typst 表格
python3 $SK/cache_lab.py table /tmp/sweep.csv --format typst \
    --columns program,block,ways,cycles,speedup,dcache_hit_rate \
    --caption "MMC 参数扫描结果"

# 5) 改 MMC 分块大小（覆盖仓库 .mem），再仿真
python3 $SK/gen_matrix.py --variant mmc --block 8 \
    --out functional_tests/matrix_multiplication/mmc_blocked.S --mem
python3 $SK/cache_lab.py sim --kind l1 --program mmc
```

## 命令参考

### `cache_lab.py sim`
跑单次仿真并解析。

| 参数 | 说明 | 默认 |
|------|------|------|
| `--kind` | `nocache` / `l1` / `l2` | `l1` |
| `--program` | `fib` `call` `vowel` `mma` `mmb` `mmc` `seq` `rand` | `mmc` |
| `--block` / `--ways` / `--cache` | L1 block 字节 / 相联度 / 容量字节 | 32 / 2 / 8192 |
| `--max-cycles` | 仿真上限（矩阵程序自动用大值） | 按程序 |
| `--no-baseline` | 跳过无缓存基准（不算 speedup） | 关 |

输出 JSON 字段：`cycles`、`icache_hits/misses`、`dcache_hits/misses`、`l2_hits/misses`、`mem_accesses`、`icache_hit_rate`、`dcache_hit_rate`、`l2_hit_rate`、`amat_icache`、`amat_dcache`、`baseline_cycles`、`speedup`。

### `cache_lab.py sweep`
参数网格扫描 → CSV。`--programs/--block/--ways/--cache` 用逗号分隔列表，遍历全组合；每个程序的无缓存基准只跑一次后复用，避免重复开销。

### `cache_lab.py parse <log|->`
把一份仿真 stdout 解析成 JSON（`-` 读 stdin）。

### `cache_lab.py table <csv|json>`
渲染表格。`--format typst|markdown`，`--columns` 选列，`--caption` 标题。

### `cache_lab.py plot <csv>`
`--kind bar|line|heatmap`，`--metric` 选指标（如 `speedup`、`dcache_hit_rate`、`cycles`）。
- `bar`：按 program 画柱状图。
- `line`：x=block，按 ways 分线。
- `heatmap`：block × ways 命中率/指标热力图。

### `gen_matrix.py`
`--variant mma|mmb|mmc`，`--block N`（仅 MMC 分块大小），`--out X.S`，`--mem`（同时汇编出 `.mem`）。生成的程序与 testbench 数据布局一致（N=32，A/B/C=0x1000/0x2000/0x3000），由 testbench 的预期 checksum 校验正确性。

## 设计说明

- **不重写处理器**：本仓库的 `src/memory/{l1_icache,l1_dcache,l2_unified_cache}.v` 已经是参数化设计，三个顶层 `top_nocache/top_l1_cache/top_l2_cache` 共用同一流水线核。Skill 只做"配置 + 运行 + 解析 + 可视化"的编排层。
- **参数覆盖而非改文件**：`cache_program_tb` / `cache_param_smoke_tb` 把 `L1_CACHE_BYTES/L1_BLOCK_BYTES/L1_WAYS` 暴露为顶层参数，因此用 `iverilog -P <tb>.<param>=<value>` 即可一键换配置，扫描时无需修改任何源码。
- **口径一致**：speedup 始终以"同一程序的无缓存基准周期 / 缓存版本周期"计算，基准与缓存版本跑在同一流水线核、同样 100 周期主存延迟下。

## 复用与分享

整个 Skill 是自包含目录，拷到任意同结构仓库的 `.claude/skills/` 下即可被其他同学的 Claude Code 直接发现并调用。若仓库结构不同，用 `--root` 指定即可。
