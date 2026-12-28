# 功能脚本导入规范（如何快速接入本工程）

目标：把外部压测/工具目录（如 `/autotest/xxx`）嵌进本仓库后，**半天内**能通过 `sanitytest.py` / `workflow_sanitytest.yaml` 跑通，且日志落在当次目录、可被平台按 entry 调度。

**命名 / `result.json` / `case_id` 强制契约**：见 [`PLATFORM_CONTRACT.md`](./PLATFORM_CONTRACT.md)（开发必须遵守）。

参考已接入样例：

| 外部源 | 工程目录 | 入口 |
|--------|----------|------|
| `/autotest/gpu_perf` | `gpu_perf/` | `gpu_perf_main` |
| `/autotest/switch_stress` | `switch_stress/` | `switch_stress_main` |
| `/autotest/lt_loop_mix_stress/stress` | `lt_stress/` | `lt_stress_main` |
| `/autotest/net_perf_test` | `net_perf/` | `net_perf_main` |

外置源树**保持独立**；工程内是一份可部署副本，后续以工程内为准做适配。

---

## 1. 目录与拷贝

```text
server_sanitytest/
  <feature>/                 # 新建包名：短、蛇形，如 net_perf
    __init__.py              # 一行说明来源即可
    remote_runner.py         # 必做：上传 / 远端执行 / 拉回日志
    …                        # 原脚本、README、依赖文件
  docs/IMPORT_FEATURE.md     # 本文
```

拷贝原则：

1. **原样拷入**可运行的最小集合（脚本 + 配置 + 小工具），不要改外部仓库。
2. 需要改路径/日志时，优先在 `remote_runner.py` 包装，少改上游脚本。
3. 大二进制/数据集不要进 git；用 DUT 已有路径或 `tool_resolve`。

---

## 2. 必做：`remote_runner.py` 契约

实现至少：

```python
HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_NAMES = (...)          # 要 scp 到 DUT 的相对文件名

def run_local(extra_argv, logger=None) -> int: ...
def run_remote(logger, host, username, password, remote_dir,
               extra_argv=None, pull_to=None, run_timeout=...) -> (rc, pulled_dir|None): ...
```

约定：

- **远端 cwd** 固定为 `remote_dir`；产物写在 `remote_dir/logs/<run_id>/`（或等价），再 **tar 拉到 `pull_to`**（调用方传入的当次日志目录）。
- 上传、建目录用 `comm.remote_run.upload_bundle`；拉回当次日志用 `pull_tar`。不要再为每个新功能重写一套 ssh/scp。
- 使用现有 `sshpass` + `ssh/scp` 即可（可抄 `gpu_perf/remote_runner.py` / `net_perf/remote_runner.py`）。
- 判定：脚本 exit code；若有 `summary.json`，再解析 `pass` / `FAIL` 行（可选）。
- **不要**去扫 `artifacts/logs` 历史目录；只认本次 `pull_to`。

---

## 3. 必做：挂到 `sanitytest.py`

### 3.1 Click 参数组 — `comm/cli_options.py`

```python
def <feature>_cli():
    return _compose(
        host_credentials(),
        click.option("--local", is_flag=True, ...),
        click.option("--remote-dir", default="/home/<feature>", ...),
        # 业务参数；若与 reboot 的 --mode 冲突，用 dest 改名，如 --mode → net_mode
        ...
    )
```

### 3.2 入口命令 — `<feature>/cli_entry.py`

`sanitytest.py` 只保留 `cli` / `run`。新入口写在功能包里，并在 `sanitytest.py` 末尾 `register(cli)`。

```python
# <feature>/cli_entry.py
def register(cli):
    @cli.command("<feature>_main")
    @<feature>_cli()
    def <feature>_main(...):
        from comm.entry_support import _emit_final_verdict
        ...
        _emit_final_verdict(...); sys.exit(rc)
```

`switchinfo_baseline_main` 在 `comm/switchinfo_baseline_entry.py`，不和 `reboot_main` 放一起。

**日志**：一律 `resolve_run_log_dirs`。workflow 下会落到  
`artifacts/logs/workflow/<run>/steps/<step_id>/`，单独跑则  
`artifacts/logs/<feature>/<run>/`。

### 3.3 注册表（只改一处）

在 `comm/entry_registry.py` 的 `ENTRIES` 加一行：命令名、logger 名、别名（可选 suite）。

```python
Entry("net_perf_main", "net_perf", (
    ("net_perf", None),
    ("ib_perf", None),
)),
```

`KNOWN_ENTRIES`、`run --entry` 选项、job 别名、Click `default_map`、workflow logger 名都从这张表生成。漏写这一行，平台 `run --entry` 会报 unknown。

---

## 4. 可选：workflow / 拓扑门禁

`comm/config/workflow_sanitytest.yaml`：

```yaml
- id: net_perf
  entry: net_perf_main
  enabled: true
  net_mode: net          # 与 Click 参数名一致（蛇形）
  # extra: "--proto tcp" # 仅当入口支持 --extra 透传时
```

- 参数写在 step 下（或顶层共用段），**不要**对非 lt_stress 入口乱写 `extra`（除非 CLI 有 `--extra`）。
- 与 `reboot.mode` 冲突时，用独立参数名（如 `net_mode`）。
- workflow 默认在每项**测后**对比当次 `switchinfo_std.json`，并写入 `switchinfo_verdict.json`。结论缺失、过期或不健康时，下一项开测前做完整复查；否则只做存活检查：基线里需要形成链路的端口仍要能读到实时配置和非零宽度。存活检查失败再做完整复查；复查仍不健康则停测。烧录和 crosslink 会把结论标为过期。成功的 `reboot_main` 若已经对比过 switchinfo，可以把结论记为健康；失败的 reboot 保持过期。`switchinfo_gate.pre: true` 时每项开测前都复查。单独跑入口时，入口自己在测试前唤醒并收集 switchinfo，测试后再对比。若本步自带同等检查，可加入  
  `comm/switchinfo_gate.py` 的 `DEFAULT_SKIP_GATE_ENTRIES`，或 step 上 `switchinfo_gate: false`。

---

## 5. 验收清单（导入完成标准）

- [ ] `python3 sanitytest.py <feature>_main --help` 有完整帮助  
- [ ] 单独跑：日志只出现在 `artifacts/logs/<feature>/…` 当次目录  
- [ ] `run --job workflow_sanitytest.yaml`：日志在 `…/workflow_…/steps/<id>/`，`steps_index.txt` 有一行  
- [ ] 远端失败时 exit ≠ 0，且 `stop_on_fail` 能停后续  
- [ ] 不依赖其它天的日志 / 工程根缓存文件  
- [ ] README 或本规范中注明：依赖（root、iperf3、工具路径等）与外置源路径  

---

## 6. 多久能导入？

按本规范、对照 `net_perf/` 或 `gpu_perf/` 抄：

| 步骤 | 粗估 |
|------|------|
| 拷贝源码 + `__init__.py` | 10–20 min |
| `remote_runner`（调用 `upload_bundle` / `pull_tar`） | 30–60 min |
| CLI + `entry_registry.ENTRIES` 一行 | 30–60 min |
| workflow 一步 + 自测 | 30–60 min |
| **合计** | **约半天**（脚本已是 DUT 可跑、仅需包装时） |

若上游强依赖本机交互 UI、或没有 CLI/exit code，需先改造成「无交互 + 明确 rc」，时间另计。

---

## 7. 反例（避免）

- 在入口里 `os.chdir` 到外置 `/autotest/...` 再跑（部署机没有这份路径会挂）  
- 结果写到固定全局目录、或按 mtime 扫整个 `artifacts/logs`  
- 只改 YAML、不在 `comm/entry_registry.py` 注册（`run --entry` 报 unknown）  
- workflow 一步用了与 reboot 相同的 `mode:` 却期望传到别的入口参数  

---

## 8. net_perf 速查

```bash
# 以太网
python3 sanitytest.py net_perf_main HOST root PASS --mode net --duration 10

# IB
python3 sanitytest.py net_perf_main HOST root PASS --mode ib --stress 60

# job / workflow
python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml --entry net_perf_main
```

详情见 `net_perf/README.md`（上游说明原样保留）。
