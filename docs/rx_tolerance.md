# UART 波特率容限与 APB 接收顺序验证

本轮用独立位时基驱动同一份 UART RTL，并在 RX FIFO 的接受边界上验证 APB 读出顺序。波特率与起始相位的关系参考 Brown 与 Pike 对 UART 8N1 的时序分析。实测容限取自本项目回归网格。[论文第 5 节](https://leepike.github.io/pubs/saljrnl.pdf#page=14)

## 独立时基仿真

`uart_rx_baud_tolerance_test` 以接收端配置的名义波特率为基准，扫描发端 **−8% 至 +8%，步进 1 个百分点**。正值表示发端更快。发端位宽按实际偏差计算到皮秒，每个数据位由独立延时驱动。起始边沿相位与 PCLK 对齐基准分别设置，随后的位边沿由发端位周期决定。

PCLK 周期为 10 ns，接收端设置为 32 或 48 个 PCLK 每位，分别对应名义位宽 320 和 480 ns。起始位下降沿在 PCLK 下降沿之后 1.5、4.0、6.5、9.0 ns 发出。每个 seed 在各组合下分别发送 `0x55` 和由该 seed 选定的一种 `0xAA` 单位翻转模式，共 272 个测量点。每档分频扫完后另发一帧名义速率的恢复帧。

独立引脚观察器逐沿核对发端时刻。每个测量点以 APB LSR 和 RBR 实际读回来判定正确接收、数据不一致、帧错误或未接收。零偏差点和恢复帧必须正确读回，回归还检查被动观测与主动事务的一致性、状态位和空闲收尾。保守实测范围取所有相位、数据模式和 seed 都通过、包含零偏差的连续网格点。结果限于本轮理想 RTL 仿真的采样组合。

## 实测容限与覆盖率

Verilator 5.054 和 Accellera UVM 2020.3.1 完成 **20 个用例 × 3 个 seed，共 60/60 次通过**。三组 seed 共测 816 个发端偏差点，其中正确读回 595 个、数据不一致 149 个、帧错误 72 个、未接收 0 个。48 个零偏差测量和 6 帧恢复检查均正确读回。[三组 seed 的日志、扫点和波形](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-coverage) · [原始回归证据](rx_tolerance/index.html)

| 接收端每位 PCLK 数 | 所有组合均读回正确的连续网格 | −6% 正确读回 | +6% 正确读回 |
| --- | --- | ---: | ---: |
| 32 | −5% 到 +5% | 10/24 | 12/24 |
| 48 | −5% 到 +5% | 8/24 | 12/24 |

使用同一编译二进制分别合并 57 次基线和 60 次完整回归的覆盖数据库。57 次重算结果与归档基线一致。原有五个 `invalid_pending` 诊断 bin 均保留，命中计数仍为零。[覆盖率审计](rx_tolerance/coverage_audit.json)

| 指标 | 57 次基线 | 60 次完整回归 |
| --- | ---: | ---: |
| 功能 bin | 272/277（98.19%） | 272/277（98.19%） |
| RTL 行覆盖 | 454/474（95.78%） | 454/474（95.78%） |
| RTL 分支覆盖 | 1,671/2,120（78.82%） | 1,701/2,120（80.24%） |

## APB 并发读取的形式化结果

以真实 APB 寄存器译码和 16 槽 RX FIFO 为受测逻辑，通过形式化用的任意 ready/valid 字节源驱动 FIFO。参考模型在 FIFO 接受时记录字节，在完成一次非空 RBR 读取时仅推进一次，并检查队首值、待取数量和存储一致性。证明采用一次初始复位、DLAB 为 0、无中途清空和合法 APB 只读访问的约束。若软件完成足够多的 RBR 读取，已接受字节会按序各读出一次。

Yosys SMTBMC 与 Z3 的 8 步基例检查及上限为 4 步的时序归纳均通过。归纳日志在第 2 步报告成功。以下可达性检查各有一份见证 VCD。

| 场景 | 达到步数 |
| --- | ---: |
| 写入新字节与非空 RBR 读取同拍 | 5 |
| 满 FIFO 读出腾位后接受等待中的字节 | 20 |
| 两个不同字节依序读出 | 7 |
| 空 RBR 读取与入队同拍，后续读出该字节 | 6 |

生产 RTL 保持原样。形式化准备过程为 Yosys 0.33 展平 APB 的 packed 寄存器数组并消去未使用的字节槽，源快照、转换产物和命令可从报告校验。证明范围从 FIFO 接受到 APB RBR 读出，UART 引脚上的接收判决由仿真覆盖。[形式化工作台](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-formal) · [原始证明报告](rx_formal/report.json)

## 复跑入口

```bash
bash scripts/run_full_regression.sh \
  --test uart_rx_glitch_test --test uart_rx_overload_test \
  --test uart_rx_phase_sweep_test --test uart_rx_concurrent_overload_test \
  --test uart_rx_baud_tolerance_test \
  --verilator-arg=--output-groups --verilator-arg=96 \
  --verilator-arg=--output-groups-size --verilator-arg=8388608 \
  --verilator-arg=-CFLAGS --verilator-arg=-O0 \
  --out results/rx_tolerance
```

形式化入口使用 Linux 上的 `yosys`、`yosys-smtbmc` 和 `z3`。

```bash
python3 flow/formal/run_rx_fifo.py --out results/rx_fifo_formal
```
