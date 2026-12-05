# RX 起始位宽度、相位与并发过载验证

本轮沿用近半位时长的起始位判定，以及发送和读回独立调度的验证方法。具体的接收容量、寄存器和中断预期以本项目修复版 UART 为准。[OpenTitan 起始位过滤](https://opentitan.org/book/hw/ip/uart/data/uart_testplan.html#rx_start_bit_filter) · [OpenTitan 并行收发与读回](https://opentitan.org/book/hw/ip/uart/data/uart_testplan.html#base_random_seq)

修复版 UVM 核心回归运行 19 个用例、3 个 seed，**57/57 通过**。两个新增用例各通过 3 次，运行工具为 Verilator 5.054 和 Accellera UVM 2020.3.1。

## 起始位宽度和相位

`uart_rx_phase_sweep_test` 使用 **32、48 个 PCLK 周期/位**两档分频。发起低脉冲的时刻相对 PCLK 下降沿分别延迟 **1.5、4、6.5、9 ns**。每档分频在半个 UART 位周期的基础上偏移 **−5、0、+5、+10、+15 ns**。每个 seed 执行 40 个组合，按预测的 PCLK 低样本数检查接收或拒绝。脉冲起止边沿避开采样沿至少 1 ns。

脉冲之后保持高电平。如果起始位被接受，RBR 应读出 `0xFF`。拒绝时核对 UART Monitor、LSR、IIR 和 IRQ。每档扫描后再发送一个合法帧，验证数据和中断恢复。seed 改变组合顺序及恢复字节。检查对象是数字仿真的采样判定。

三个 seed 共执行 **120 次判定**，接受和拒绝各 60 次。以 32 个 PCLK 周期/位为例，同样是 165 ns 的脉冲，1.5 和 4 ns 相位时采到 17 个低样本，帧被接受。6.5 和 9 ns 相位时采到 16 个低样本，帧被拒绝。工作台按实际 VCD 边沿复核脉宽、相位和 RBR 读回。

## 并发过载与恢复

`uart_rx_concurrent_overload_test` 先把 16 槽 FIFO 和接收器的暂存字节填满，再执行两轮饱和、释放和补入。每轮先确认两帧在饱和时没有进入读回队列。一次空闲 RBR 读取释放暂存字节，下一次 RBR 读取在新帧的数据位内完成。以被动 APB Monitor 的事务完成时间和 UART Monitor 的帧窗口核对实际重叠。

每次运行核对 **26 帧引脚输入、22 次顺序读回、4 帧未进入读回队列、2 次 RBR 与 RX 帧重叠**，最后用 `0xD3` 检查排空后的恢复。并发窗口的证据是串行接收和总线读取的时间重叠。

## 覆盖对照

使用同一个仿真可执行文件，把前一轮的 51 个测试/seed 身份单独合并，复现了已发布的覆盖率和诊断集合。57 次合并中，短起始位拒绝分支由 **9 次命中增加到 69 次**。新增的 60 次对应 3 个 seed 各 20 个拒绝点。[覆盖审计](rx_stress/coverage_audit.json)

| 指标 | 前一轮 51 次 | 本轮 57 次 |
| --- | ---: | ---: |
| 功能 bin 命中 | 272/277（98.19%） | 272/277（98.19%） |
| RTL LCOV 行 | 454/474（95.78%） | 454/474（95.78%） |
| RTL LCOV 分支记录 | 1,671/2,120（78.82%） | 1,671/2,120（78.82%） |

5 个无效中断诊断 bin 继续计入分母。宽度与相位组合及并发事务通过对应检查、日志和波形展示。

## 复跑与证据

```bash
bash scripts/run_full_regression.sh \
  --test uart_rx_glitch_test --test uart_rx_overload_test \
  --test uart_rx_phase_sweep_test --test uart_rx_concurrent_overload_test \
  --out results/rx_stress
```

工作台保留 45→51 次对照及本轮 51→57 次对照，可从新增用例打开逐 seed 日志和波形。[51→57 次覆盖对照](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-coverage-stress) · [原始回归证据](rx_stress/index.html)
