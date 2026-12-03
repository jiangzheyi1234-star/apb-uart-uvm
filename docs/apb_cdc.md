# 双时钟 APB 外设集成

`apb_peripheral_cdc_top` 将主机 APB 域 `PCLK` 与外设域 `PERIPH_CLK` 分开。目标域复用原有 UART、64 × 32 位 RAM 和 March C− MBIST，地址和寄存器副作用沿用[子系统规格](subsystem.md)。已有单时钟顶层可独立使用。

```mermaid
flowchart LR
    Master["APB 主机 · PCLK"] <--> Source["请求缓存与响应返回"]
    Source <-->|"双触发器控制握手 · 保持数据总线"| Target["APB 从端访问 · PERIPH_CLK"]
    Target <--> UART["UART"]
    Target <--> Memory["RAM / MBIST"]
```

## 接口与时序

- **主机端**接 12 位地址、32 位数据的 APB3。源端在 SETUP 时锁存地址、方向和数据并翻转请求位。一次仅接受一笔事务，等待期间主机按 APB 保持 `PSEL`、`PENABLE` 和事务字段。
- **外设端**对请求位做两级同步，在检测到翻转后取出已经保持稳定的请求数据，生成独立的 SETUP 和 ACCESS 阶段。目标端等待 `PREADY` 并保持控制与数据，完成时锁存 `PRDATA`、`PSLVERR` 并翻转确认位。源端同步确认后才返回 `PREADY`，因此请求和响应各自的多位数据稳定跨域。事务完成后的下一周期支持在 `PSEL` 保持为高时进入新 SETUP。
- **复位**由低有效的公共 `RSTN` 驱动。两个域异步断言，各用两级触发器同步释放。主机使用顶层导出的 `PRESETN`，目标域使用桥接器的本地复位。复位清空在途握手。若外设已经接受了写入，该副作用仍可能存在。若复位期间目标时钟停止，目标本地复位保持断言直到收到两个释放边沿。
- **系统边界**中 `tx_o` 和 `event_o` 属于外设时钟域。若主机域消费中断，需在系统集成时为事件持续时间及同步方式单独定义接口。传输进度依赖两个时钟继续运行以及从端最终返回 `PREADY`。

## 仿真验收

| 检查 | 测试与判据 |
| --- | --- |
| 背靠背读写 | `PSEL` 持续拉高，依次访问 RAM 首末字和 UART DLAB 寄存器。监测目标端每条 SETUP、ACCESS、等待期间的地址与数据，按顺序核对主机→外设协议。 |
| 错误返回 | 核对未映射、未对齐、只读寄存器写、只写寄存器读、MBIST 忙时 RAM、重复启动 MBIST 六类 `PSLVERR`。 |
| 子系统并行行为 | 启动 MBIST 后检查 UART 环回字节 `0xA6`，等待 `DONE` 并检查测试后 RAM 内容。 |
| 跨域复位 | 在目标读刚进入 ACCESS 时停目标时钟，确认主机保持等待。异步断言复位后先释放主机，目标时钟恢复后核对两级释放、无旧请求重放及新读写正常。 |

Icarus Verilog 12.0 的四次运行均通过。以下事务计数为完成的主端与目标端事务，含两边均观察到的错误响应。各场景另有一次目标已取到 SETUP 但在提交前被复位的读事务。

| 主机周期 (ns) | 外设周期 (ns) | 外设启动偏移 (ns) | 两端各完成事务 | 主端等待周期 | 目标端等待周期 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 6 | 22 | 2 | 184 | 3,536 | 6 |
| 22 | 6 | 1 | 61 | 244 | 6 |
| 10 | 14 | 3 | 139 | 1,212 | 6 |
| 10 | 10 | 2 | 120 | 846 | 6 |

合计 504 笔已完成事务在两端一一对应，另有四次复位中止。主端计数受 UART 和 MBIST 轮询次数影响。等待周期用于复查总线过程。

检查器负向对照使用单独的桥接器副本，将源端响应寄存器的 `s_rsp_error <= m_rsp_error` 暂改为 `s_rsp_error <= 1'b0`。10 ns / 14 ns 的配置在读未对齐地址 `0x101` 时触发 `PSLVERR=0, expected 1` 并非零退出。正式 RTL 的相同配置通过检查。

### 在工作台核对复位

打开 10 ns / 14 ns 用例的复位窗口。约 15,795 ns 外设时钟暂停，15,840 ns 断言公共复位，15,880 ns 撤销公共复位。主机本地复位在 15,895 ns 释放，外设本地复位仍保持低位。外设时钟恢复后，外设本地复位在第二个上升沿（15,928 ns）释放。此后检查旧请求未重放，并用新的 APB 读写验证恢复。 [回归列表](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#cdc) · [交互波形](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#cdc-reset) · [同次仿真日志](cdc/close_rates/simulation.txt) · [原始 VCD](cdc/close_rates/waves.vcd)

## 复跑

在装有 Python 3.10+、Icarus Verilog 和 Yosys 的 Linux 或 WSL 中进入仓库。

```bash
python3 py/run_cdc_regression.py --trace --out results/apb_cdc
yosys -Q -l results/apb_cdc/synthesis.log -s flow/frontend/cdc_bridge.ys
```

每次选择新输出目录。报告记录编译使用的源码 SHA-256、时钟条件、同次日志和波形路径。VCD 可选看主端 `PSEL/PENABLE/PREADY`、`dut.peripheral_*` 通道、`dut.bridge_i` 的请求和确认位，以及两端本地复位。Yosys 0.33 的桥接器通用综合和 `check -assert` 已通过。综合后保留 8 个 `ASYNC_REG` 标记信号，来自请求、确认和两个复位释放链。

## 实现交接

时序交付时，分别对 `PCLK`、`PERIPH_CLK` 建时钟，基于综合映射把单比特控制例外限制到首级同步器的 D 输入，并对后级保留域内时序检查。对请求和响应保持总线，按协议可用的稳定窗口约束数据路径延迟和组内偏斜。复核同步器布局、复位释放的 recovery/removal，以及目标端时钟可能停止的系统条件。当前证据覆盖 RTL 多时钟回归和桥接器通用综合。物理 CDC/RDC、MTBF、全芯片时序和独立单域复位属于后续集成验证范围。
