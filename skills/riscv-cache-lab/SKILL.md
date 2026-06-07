---
name: riscv-cache-lab
description: 指导并自动化"为流水线 RISC-V 处理器加缓存"的完整实验流程——参数化缓存 RTL 配置、矩阵/数组测试程序生成、Icarus 仿真与日志解析、block×ways×容量参数扫描、命中率/加速比表格与图表生成。当用户要在 RV32I 流水线处理器上集成 L1/L2 Cache、跑缓存性能实验、做参数探索、或生成实验报告数据时使用。
---

# RISC-V 缓存实验 Skill

把"在四级流水线 RISC-V 处理器上加缓存并评估性能"这件事，从手工劳动变成可重复、可脚本化的流程。本 Skill 假定处理器主体（IF/ID/EX/MEM-WB、forwarding、hazard）已经存在，重点覆盖缓存层次的设计指导 + 仿真/数据自动化。

## 何时用

- 在已有流水线 RV32I 核上集成 L1 I-Cache / D-Cache（哈佛结构）、可选统一 L2。
- 实现"缺失时流水线停顿 + 插气泡"，接固定延迟主存模型。
- 跑无缓存基准、L1、L1+L2 三种形态，算命中率、AMAT、加速比。
- 做 `block size × associativity × capacity` 参数探索，出表格、折线图、热力图。
- 为实验报告批量生成数据与图。

## 缓存设计要点（指导 Agent 时遵循）

1. **参数化优先**：缓存容量 / block 大小 / 相联度一律用 Verilog `parameter`，由顶层透传。SETS = `CACHE_BYTES/(BLOCK_BYTES*WAYS)`，便于一处改参数全链路生效。本仓库 `src/memory/l1_icache.v`、`l1_dcache.v`、`l2_unified_cache.v` 已是此结构，照抄其 localparam 推导。
2. **统一握手接口**：上下级之间用 `req_valid/req_ready` + `resp_valid/resp_ready` 握手，miss 时整 block 传输走 `lower_resp_block_rdata`（一次 block 访问记一次主存延迟，不要按 word 拆成 N 次 100 周期）。参见 `docs/memory_handshake_interface.md`。
3. **控制器 FSM**：IDLE/COMPARE → MISS_REQ → MISS_WAIT →（写回时 WB_REQ/WB_WAIT）→ FILL。写直达 L1 写缺失走写分配；L2 写回 + 写分配，只在替换脏块时写主存。
4. **流水线交互**：I-Cache miss 冻结 PC 与 IF/ID，并清零 ID/EX 控制信号插气泡（否则错误指令会写回/写存）。D-Cache miss 冻结 IF/ID、ID/EX、EX/MEM。hazard/control 单元要接受外部 `stall` 输入。
5. **性能计数器**：`cycles`、`icache_hits/misses`、`dcache_hits/misses`、`l2_hits/misses`、`mem_accesses`，全部做成可读寄存器，testbench 直接打印。
6. **三种顶层**：`top_nocache`（直连主存，基准）、`top_l1_cache`、`top_l2_cache`，共用同一流水线核，保证比较口径一致。

## 自动化 CLI

入口 `scripts/cache_lab.py`（仿真/扫描/解析/表格/图）与 `scripts/gen_matrix.py`（测试程序生成）。需要 `iverilog`+`vvp`（oss-cad-suite），`plot` 子命令额外需 `matplotlib`/`numpy`，`gen_matrix --mem` 需 `riscv64-unknown-elf` 工具链。

工程根目录自动探测（向上找含 `src/memory` 与 `tb/cache_tb` 的目录），也可 `--root` 或环境变量 `CACHE_LAB_ROOT` 指定。

### 1. 单次仿真（自动跑无缓存基准并算加速比）

```bash
python3 scripts/cache_lab.py sim --kind l1 --program mmc --block 32 --ways 2 --cache 8192
```

输出 JSON：cycles、各级 hit/miss、命中率、AMAT、baseline_cycles、speedup。`--kind` ∈ `nocache|l1|l2`；`--program` ∈ `fib|call|vowel|mma|mmb|mmc|seq|rand`。加 `--no-baseline` 跳过基准。

### 2. 参数扫描 → CSV

```bash
python3 scripts/cache_lab.py sweep --programs mmc,seq,rand \
    --block 16,32,64 --ways 1,2,4 --cache 8192 --out sweep.csv
```

遍历 `programs × block × ways × cache` 全组合，每个程序的无缓存基准只跑一次后复用。

### 3. 解析既有日志

```bash
vvp build/cache_program_tb.vvp +TEST_ID=6 ... | python3 scripts/cache_lab.py parse -
```

### 4. CSV/JSON → Typst / Markdown 表格

```bash
python3 scripts/cache_lab.py table sweep.csv --format typst \
    --columns program,block,ways,cycles,speedup,dcache_hit_rate \
    --caption "MMC 参数扫描" > table.typ
```

### 5. CSV → 图（柱状 / 折线 / 命中率热力图）

```bash
python3 scripts/cache_lab.py plot sweep.csv --kind heatmap \
    --metric dcache_hit_rate --out figures/mmc_heatmap.png
python3 scripts/cache_lab.py plot sweep.csv --kind line --metric speedup
```

### 6. 参数化生成测试程序（汇编 + .mem）

```bash
# 改 MMC 分块大小做分块探索，直接覆盖仓库里的 .mem
python3 scripts/gen_matrix.py --variant mmc --block 8 \
    --out functional_tests/matrix_multiplication/mmc_blocked.S --mem
# 重新生成标准 MMA / 交换循环 MMB
python3 scripts/gen_matrix.py --variant mma --out /tmp/mma.S --mem
```

生成的汇编与 `tb/cache_tb/cache_program_tb.v` 的数据布局（A=0x1000/B=0x2000/C=0x3000，N=32）一致，testbench 会用预期 checksum 校验正确性（不匹配则 `$fatal`）。

## 典型工作流

1. `sim --kind nocache` 取各程序基准周期。
2. `sim --kind l1` / `--kind l2` 取缓存版本，确认加速比与命中率合理。
3. `sweep` 跑 block×ways 网格 → `plot --kind heatmap` 出关联性热力图 → `table` 出 Typst 表，贴进 `report/finalReport.typ`。
4. 需要不同分块策略时用 `gen_matrix` 重生成 MMC 的 .mem 再 `sim`。

## 注意

- 矩阵程序约 2–3M 周期，单次仿真数十秒；扫描组合多时建议后台跑。
- 不追求覆盖所有边角，能跑通实验典型任务即可（见题目 6.4）。
- 详细参数与示例见同目录 `README.md`。
