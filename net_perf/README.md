# 网卡性能测试

> 本目录自 `/autotest/net_perf_test` 纳入 `server_sanitytest`；外置源树仍独立。  
> 工程入口：`python3 sanitytest.py net_perf_main …`（见仓库 `docs/IMPORT_FEATURE.md`）。

按网线把本机网口配成对，测带宽和时延。入口是 `perf_test.sh`，第一个参数选模式，其余参数交给对应脚本。需要 root。

```bash
./perf_test.sh ib
./perf_test.sh ib --bdf 06:00.0 --duration 10 --mps keep --stress 60
./perf_test.sh net
./perf_test.sh net --proto tcp --bdf 16:00.0,16:00.1 --mtu 9000 --parallel 8 --stress 60
```

`ib_perf_test.sh`、`net_perf_test.sh` 仍可单独执行，参数与上面去掉模式后的部分相同。`--help` 打印用法。

## 文件

| 文件 | 作用 |
| --- | --- |
| `perf_test.sh` | 入口，`ib` 或 `net` |
| `ib_perf_test.sh` | InfiniBand，perftest |
| `net_perf_test.sh` | 以太网，iperf3 和 sockperf |

## 参数

两个模式都有：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--bdf` | 自动配对 | 一个口按网线找对端；`06:00.0,08:00.0` 显式指定一对；可重复 |
| `--duration` | `5` | 功能测试带宽时长，正整数秒 |
| `--mps` | `512` | 每次把 MaxPayload 设为 512。`keep` 保持现状。不会设得比上游端口更高 |
| `--stress` | `0` | 功能测试后再压测这么多秒。`0` 不压测。每一项都打满这段时间 |

只用于 IB：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--size` | `512K` | 带宽消息大小。512KB 使用 1 个 QP，队列深度保持 perftest 默认 |

只用于以太网：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--mtu` | `9000` | 测试 MTU。未指定且大包不通时，这对口改用 1500。`keep` 保持当前 MTU |
| `--parallel` | 按速率 | 每条链路的 iperf3 流数。不写则按下表，且不超过绑到的核数 |
| `--proto` | `all` | `tcp` 只跑 TCP 带宽、时延和压测。`udp` 只跑 UDP。`all` 两项都跑 |

未指定 `--parallel` 时的流数：1 Gb/s 及以下 1 条，10 Gb/s 为 2，25 和 50 Gb/s 为 4，100 Gb/s 及以上 16 条。节点上 CPU 够多时，100 Gb/s 及以上每口用 16 个物理核做中断和队列。这一档单个 iperf3 进程打不满链路，所以按核拆成多个进程；有超线程时进程绑到对应的兄弟线程，中断留在物理核并按完成队列对应，发送队列跟进程核走。测试期间把 CPU 频率策略改成 performance，结束时改回。

## 怎么跑

脚本用临时命名空间和 `100.1.<对序号>.1/2` 打流。测完把网口放回根命名空间，清掉测试地址，链路保持 up，只删除本次创建的 `ibperf_*` / `netperf_*` 命名空间。以太网还会恢复改过的 MTU 和主机 sysctl。

已经有 `ib_write_bw`、`ib_send_bw`，或 `iperf3`、`sockperf` 在跑时直接退出，不会杀掉现有进程。

### IB

依赖 `ib_write_bw`、`ib_send_bw`、`ib_write_lat`、`ib_read_lat`、`opensm`。当前不是 IB 模式时退出。卡支持 `LINK_TYPE` 时打印 `mlxconfig` 命令，写入后要重启才生效。卡没有这个参数时直接说明不能切到 IB，不打印切换命令。每个 Port GUID 若还没有 opensm，会起一个 `opensm -g <GUID> -B -p 14`。某个口起不来不会让整次测试失败。

带宽是所有已准备好的端口对同时打同一项，这项结束再打下一项。时延一对一对打。顺序：

1. `write-uni`：`ib_write_bw`，单向，不加 `-b`
2. `write-bi`：`ib_write_bw -b`
3. `send-bi`：`ib_send_bw -b`
4. `ib_write_lat`、`ib_read_lat`：2 字节，100000 次，看 t_typical
5. 若 `--stress N`：再按 write-uni、write-bi、send-bi 各打 N 秒

IPoIB MTU 不改。

### 以太网

依赖 iperf3 3.7 及以上（需要 `--bidir`）和 python3。没有 sockperf 时跳过时延，带宽照常测。当前不是以太网模式时同样只提示，不自动改模式。卡支持 `LINK_TYPE` 时打印 `LINK_TYPE_Pn=2`；卡没有这个参数时说明不能切换。

自动配对先关掉一个口，看本机另一个口是否掉线。有的卡关掉一端后对端链路仍保持，这时再把两个口放进临时命名空间互 ping。只有一个口能通，就配成一对。

功能测试一对一对打。默认是 TCP 单向、TCP 双向、UDP 单向，然后 sockperf 的 TCP / UDP 时延（64 字节，5 秒，看 p50）。`--proto tcp` 或 `--proto udp` 只留对应的带宽、时延和压测。压测在全部功能测试之后，所有端口对同时打，顺序仍是 TCP 单向、TCP 双向、UDP 单向。

不限网卡厂商。会在根命名空间调大 TCP 缓冲、backlog、budget，并打开 GRO/GSO/TSO。不改中断合并。

## 判定

速率取这一对两个口里较低的那个。PCIe 按每一跳两端能力的较小值判断，例如对端是 Gen4 时，Gen5 下游口跑在 16GT/s 算通过。链路没满速的这一对跳过。

IB，按端口速率 `R`（Gb/s）。HDR 200 时单向 190、write 双向 370、send 双向 340：

| 项目 | 通过条件 |
| --- | --- |
| write 单向 | 平均带宽 ≥ `R × 0.95` |
| write 双向 | 平均带宽 ≥ `R × 1.85` |
| send 双向 | 平均带宽 ≥ `R × 1.70` |
| write 时延 | t_typical ≤ 5 us |
| read 时延 | t_typical ≤ 8 us |
| 压测 | 每 5 秒采样的最低值不低于上表带宽阈值，且两端端口错误计数不增加 |

以太网，按链路速率 `R`（Gb/s）。200 GbE 时单向 180、双向 340：

| 项目 | 通过条件 |
| --- | --- |
| TCP 单向、UDP 单向 | ≥ `R × 0.90` |
| TCP 双向 | ≥ `R × 1.70` |
| UDP | 另外要求丢包 ≤ 1% |
| TCP 时延 | p50 ≤ 20 us |
| UDP 时延 | p50 ≤ 15 us |
| 压测 | TCP 看每 5 秒采样的最低值；UDP 看整段接收。阈值与上面相同 |

功能测试的带宽以工具结果为准。压测的最低值来自网卡计数器：IB 用 `port_xmit_data`，以太网用 `tx_bytes` / `rx_bytes`。单向看客户端发送，双向把两端发送加在一起；以太网 UDP 单向看服务端接收。计数器含报文头，实时数字可以略高于 iperf3。

汇总里出现 `FAIL` 时进程退出码为 1。

## 实时流量

压测期间每秒打印一行，并立刻写入日志。格式：

```text
流量 write-uni  06:00.0-mlx5_2<->06:00.1-mlx5_3  198.61 Gb/s
流量 tcp-uni  16:00.0-ens5f0<->16:00.1-ens5f1  186.20 Gb/s
```

这 1 秒的数字只用于观察。PASS/FAIL 仍用每 5 秒的采样。

## 结果目录

每次在当前目录新建一个目录，日志、JSON 和页面放在一起：

```text
logs/ib_20261112_110200/ib_20261112_110200.log
logs/ib_20261112_110200/platform.json
logs/ib_20261112_110200/summary.json
logs/ib_20261112_110200/report.html
```

以太网目录名以 `net_` 开头。开跑时收集同一份软硬件配置：主机、系统、内核、机型、BIOS、CPU、内存、GPU、物理网卡和已安装工具，写入 `platform.json`，并放进 `summary.json` 的 `platform` 和 HTML 的「软硬件配置」。`summary.json` 另外含参数、总判定、汇总行和每条用例。`report.html` 按带宽、时延、压测分表，用浏览器打开即可。结束时日志里有 `数据:` 和 `报告:` 两行路径。没有 python3 时 IB 仍能测完，但不生成这些文件；以太网解析 iperf3 结果需要 python3，没有则直接退出。
