# APB UART 验证与调试流程

验证计划把 APB 握手、UART 收发、FIFO 和错误状态要求映射到实际用例。动态验证检查引脚与寄存器行为。形式验证从 RX FIFO 接受字节起，检查通过 APB 读出字节的顺序和次数。[工作台流程图](index.html#verification-flow) · [验证计划](verification_plan.md)

```mermaid
flowchart TB
    P["需求与验证计划"]
    subgraph S["UVM 动态验证"]
        S1["APB Agent 配置并访问寄存器<br/>UART Agent 向 RX 注入帧"]
        S2["Monitor 独立观察总线和引脚<br/>Scoreboard 比对，SVA 检查接口"]
        S3["归档原始结果、日志、覆盖库与可用波形"]
        S1 --> S2 --> S3
    end
    subgraph F["RX 形式验证"]
        F1["APB 译码和 16 槽 RX FIFO<br/>ready/valid 字节源"]
        F2["8 步 BMC 基例与时序归纳<br/>已接受字节按序读出"]
        F3["求解日志、模型假设和 4 份可达性见证"]
        F1 --> F2 --> F3
    end
    P --> S1
    P --> F1
    S3 --> R["修复版 20 个用例 × 3 seed，60/60 PASS<br/>独立时基扫点 816 个"]
    S3 --> D["定位原始 FAIL 的首错和运行身份"]
    D --> Q{"有同次 VCD？"}
    Q -->|有| W["按完成拍核对 APB 与串口"]
    Q -->|缺失| T["保留原记录，按原配置开 TRACE"]
    T --> W
    W --> C["对照修复前后，再跑同场景和扩展回归"]
```

## 回归提速与结果核对

在同一台 WSL 主机上，用相同的 Verilator 5.054 二进制、20 个用例和 3 个 seed 做一次前后对照。两次均执行缓存构建，开启全量覆盖和 TRACE。

| 观察项 | 原串行流程 | 三路并行与单次覆盖库合并 |
| --- | ---: | ---: |
| 回归总耗时 | 213.09 s | 83.26 s |
| 覆盖导出子进程耗时合计 | 22.49 s | 11.36 s |
| 完成情况 | 60/60 PASS | 60/60 PASS |

每个用例和 seed 有独立的输出目录，报告按计划顺序保存。两次运行的 60 份逐次覆盖库、60 份 VCD、合并覆盖库和 LCOV 都通过逐文件 SHA-256 核对。PASS 核对日志中的启动类名、完成类名和完成后的 UVM 汇总，要求错误与致命错误均为零。要求生成的波形或覆盖数据库为空时，该次运行不能判为 PASS。

使用真实 smoke 通过日志验证判定规则时，把它绑定到波特率容限用例或重复原完成标记，严格检查均拒绝，原始仿真状态仍保留。两次测量保留各自的日志。日志中的输出路径和主机耗时随运行变化。

Verilator 并行参数是 `--run-jobs 3`。在原回归命令中加入该参数并指定一个新的输出目录即可复跑。耗时取自本机共享缓存构建的两次运行。[在线耗时对照](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-performance) · [逐用例一致性清单](rx_performance/equivalence.json) · [60 组回归命令](rx_tolerance.md#复跑入口)

## 从一条原始 FAIL 到复验

1. 从验证计划选中用例和 seed，确认套件、RTL 版本和故障配置。打开原始日志，看第一条 `UVM_ERROR` 或 `UVM_FATAL` 的时间、检查器 ID 和期望值。 [计划与回归](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#plan)
2. 优先打开同次 VCD。缺失时用原来的用例、seed 和配置开 TRACE 复跑，核对源码快照、工具、编译选项和二进制身份。工作台给复现波形独立身份，并保留原始 FAIL。 [TRACE 复现说明](dashboard.md#trace-复现)
3. 在 APB 上升沿以 `PSEL && PENABLE && PREADY` 识别完成的访问，核对沿前 `PRDATA`。按 LSR 与 RBR 的读取顺序，把状态标志和对应 RX 字节对上，同时确认 UART 引脚上的错误是否确实注入。
4. 用 `uart_error_association_test` 的 seed 1 对照同一需求。当前队首是错误偶校验字节 `0x96` 时，原版读出 `LSR=0x61`，修复版读出 `0x65`。在 **16,875 ns** 的 LSR 完成读拍，两者经 `0x0C` 掩码分别得到 `0x00` 和 `0x04`，期望是 `0x04`。修复把 PE/FE 随字节存入 FIFO，由当前队首生成 LSR。该定向测试的三组 seed 从原版 3 次 FAIL 变为修复版 3 次 PASS，扩展回归另独立统计。 [LSR 同次证据](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#overview) · [检查器与源码](verification_plan.md#rx-fifo-错误状态关联)

修复版的 60 次回归包含独立发端的波特率和起始相位扫描。每个测量点记录实际接收结果，UVM 验收另外检查标称速率、恢复和观测一致性。形式证明假定一次初始复位、DLAB 为 0、无 FIFO 清空和合法 APB 只读访问。每个已接受字节的最终交付以软件完成足够多的读操作为条件。 [60 次覆盖对照与扫点](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-coverage) · [证明、假设与见证 VCD](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-formal)
