# UART 接收毛刺与过载验证

两项测试使用修复版 UART RTL、Verilator 5.054 和 Accellera UVM 2020.3.1。核心回归由 15 个用例扩展到 17 个，仍使用 seed 1、2、3。扩展回归的 51 次运行均通过，其中新增场景各通过 3 次。[历史覆盖对照与逐次波形](https://jiangzheyi1234-star.github.io/apb-uart-uvm/#rx-coverage-history) · [原始证据](rx_augmentation/index.html) · [后续 RX 压力测试](rx_stress.md)

## 检查与结果

| 用例 | 激励与检查 | 结果 |
| --- | --- | --- |
| `uart_rx_glitch_test` | 配置 32 个时钟的位周期，注入 1、8、15 个时钟宽的低脉冲，检查 UART Monitor、LSR 及中断。随后注入 `0xA6`，验证 RBR、Scoreboard 和中断置位与撤销。 | 3/3 PASS |
| `uart_rx_overload_test` | 在暂停 APB 排空的条件下连续发送 24 帧。核对前 17 帧按序读出，确认其余 7 帧未进入可读队列，再验证 `0xD3` 可以正常接收。 | 3/3 PASS |

过载检查适用于同一 8N1 配置下、整段发送期间暂停排空的有限突发。接收容量包含 16 个 FIFO 槽位和接收器保留的一个字节。

## 覆盖对比

| 指标 | 原核心回归 45 次 | 扩展核心回归 51 次 |
| --- | ---: | ---: |
| 功能 bin 命中 | 272 / 277（98.19%） | 272 / 277（98.19%） |
| RTL LCOV 行 | 453 / 474（95.57%） | 454 / 474（95.78%） |
| RTL LCOV 分支记录 | 1,670 / 2,120（78.77%） | 1,671 / 2,120（78.82%） |

使用同一个仿真可执行文件，把原 45 个运行身份的覆盖数据库单独合并，结果与已发布基线相同。加入新增 6 次运行后，`rtl_fixed/uart_rx.sv` 的短脉冲拒绝分支由 **0 次变为 9 次命中**，对应一行和一个分支记录的增量。5 个无效中断诊断 bin 继续计入 277 个功能 bin 的分母。[同一编译产物的覆盖核对](rx_augmentation/coverage_audit.json) · [拒绝路径](../rtl_fixed/uart_rx.sv#L94-L102)

工作台的「覆盖与缺口」可打开两份原生覆盖数据库。在「计划与回归」中展开「UART RX · 抗干扰与过载」，选择任意 seed 可打开同次仿真日志和 VCD。毛刺波形可核对脉冲宽度和恢复读回，过载波形可核对饱和突发后的连续 RBR 读回。

## 复跑

在项目根目录使用已有的 Linux 或 WSL 工具链运行。选择新输出目录保留本次的编译记录、每次仿真的覆盖数据和原始波形。

```bash
bash scripts/run_full_regression.sh \
  --test uart_rx_glitch_test --test uart_rx_overload_test \
  --out results/rx_robustness
```
