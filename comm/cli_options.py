"""Shared Click option groups for flashfw / reboot / sanitytest.

Entries: flashfw_main, reboot_main,
reboot_main, lane_margin_main, gpu_perf_main, lt_stress_main.

Compose with @_compose(...). Order of decorators is top-to-bottom as listed
(last decorator in the list is applied first, matching Click convention).
"""
import click

from comm.config_loader import get_diagnostics_tools, get_profile, list_fw_catalog

_SANITY = get_profile("sanity")


def _diag_default():
    """Lazy default so lab_config.yaml edits apply without stale import-time pin."""
    return get_diagnostics_tools(fallback=_SANITY.get("_diagnostics_tools"))


# Compat alias for older `from comm.cli_options import _DIAG_DEFAULT`
_DIAG_DEFAULT = _diag_default


def _sd(key, fallback):
    val = _SANITY.get(key) if isinstance(_SANITY, dict) else None
    return fallback if val is None else val


def _fw_platform_project_help():
    """Build help hint: platform → projects from fw_products.yaml."""
    try:
        rows = list_fw_catalog()
    except Exception:
        rows = []
    if not rows:
        return "见 comm/config/fw_products.yaml"
    by_plat = {}
    for r in rows:
        by_plat.setdefault(r["platform"], []).append(r["project"])
    parts = ["%s[%s]" % (plat, "/".join(projs)) for plat, projs in by_plat.items()]
    return "；".join(parts)


_FW_CATALOG_HINT = _fw_platform_project_help()


def _compose(*decorators):
    def wrap(func):
        for deco in reversed(decorators):
            func = deco(func)
        return func
    return wrap


# --- arguments ---

def host_credentials():
    """HOST/USER/PASS；可用 --job 提供，故 CLI 上改为可选后再校验。"""
    return _compose(
        click.argument("host", required=False, default=None, metavar="HOST"),
        click.argument("username", required=False, default=None, metavar="USERNAME"),
        click.argument("password", required=False, default=None, metavar="PASSWORD"),
    )


def job_option():
    """``--job``：平台下发的运行参数 YAML。"""
    return click.option(
        "--job", "job",
        default=None, type=click.Path(exists=False, dir_okay=False),
        help="运行参数 YAML（平台写入）；CLI 显式参数优先。也可用环境变量 REBOOT_JOB_CONFIG",
    )


def crosslink_option(when_omitted="不写则本入口不配置 fabric"):
    """各入口共用的 fabric 配置，只认 ``--crosslink`` / YAML ``crosslink``。"""
    from comm.crosslink_fun import crosslink_help

    return click.option(
        "--crosslink", default=None, type=str,
        help=crosslink_help(when_omitted),
    )


def bmc_arguments():
    return _compose(
        click.argument("bmc_ip", required=False, metavar="[BMC_IP]"),
        click.argument("bmc_user", required=False, metavar="[BMC_USER]"),
        click.argument("bmc_pass", required=False, metavar="[BMC_PASS]"),
    )


def pdu_arguments():
    return _compose(
        click.argument("pdu_ip", required=False, metavar="[PDU_IP]"),
        click.argument("pdu_ports", required=False, metavar="[PDU_PORTS]"),
    )


# --- shared options ---

def tool_uart_options():
    """--tool + --uart1..4 (all entries)."""
    return _compose(
        click.option(
            "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
            help="Diagnostics 包名、zip 路径，或 DUT 上 diagnostics 绝对路径",
        ),
        click.option("--uart1", default=None, help="可选覆盖 sw-0；默认按 Switch ID 自动映射"),
        click.option("--uart2", default=None, help="可选覆盖 sw-1；默认按 Switch ID 自动映射"),
        click.option("--uart3", default=None, help="可选覆盖 sw-2；默认按 Switch ID 自动映射"),
        click.option("--uart4", default=None, help="可选覆盖 sw-3；默认按 Switch ID 自动映射"),
    )


def flash_options(git_or_svn_default=None):
    """Firmware / platform options (flashfw + sanitytest)."""
    return _compose(
        click.option(
            "--git-or-svn", default=git_or_svn_default,
            help="未指定 --fw-tar/--fw-image-path* 时的固件来源：git 或 svn",
        ),
        click.option(
            "--platform", default="yunxi", show_default=True,
            help="平台（提示：%s）" % _FW_CATALOG_HINT,
        ),
        click.option(
            "--projectname", default="yunduv", show_default=True,
            help="项目，需与 --platform 对应（提示：%s）" % _FW_CATALOG_HINT,
        ),
        click.option(
            "--cfg", default="cfg1", show_default=True,
            help="多配置机型选 cfgN（默认 cfg1）。包内仅一个 all_image（含新版 unified multi-cfg）或仅一种 cfg 时忽略",
        ),
        click.option(
            "--release", default=None,
            help="release 或 debug。svn/git 省略时仍按 release；"
                 "本地压缩包省略时按文件名里的 debug/release 判定",
        ),
        click.option(
            "--fw-branch", default="master", show_default=True,
            help="git 编译前切换分支（短名即可，自动对应 remotes/origin/<name>；不存在则编译前报错）",
        ),
        click.option(
            "--fw-tar", default=None, type=str,
            help="执行机本地固件：压缩包(.tar.gz/.zip)或直接 .bin。"
                 "带内一次烧录各 Switch 共用此镜像；不写时从 SVN 拉最新包。"
                 "各片不同镜像时用 --fw-image-path1/2…",
        ),
        click.option(
            "--fw-image-path1", default=None, type=str,
            help="sw-0/Index0：执行机 .bin/压缩包或 DUT 绝对路径（带内可覆盖共用 --fw-tar）",
        ),
        click.option(
            "--fw-image-path2", default=None, type=str,
            help="sw-1/Index1：同上",
        ),
        click.option(
            "--fw-image-path3", default=None, type=str,
            help="sw-2/Index2：同上",
        ),
        click.option(
            "--fw-image-path4", default=None, type=str,
            help="sw-3/Index3：同上",
        ),
        click.option("--flash-timeout", type=int, default=1800, show_default=True, help="单路烧录超时秒数"),
        click.option(
            "--compile-timeout", type=int, default=None,
            help="编译机 clone/build/pack 的 SSH 超时秒数（默认读 lab_config.yaml compile_cmd_timeout=1800）",
        ),
        click.option(
            "--config", default="comm/config/lab_config.yaml", type=str, show_default=True,
            help="实验室配置 lab_config.yaml（编译机/git/svn/diagnostics）",
        ),
    )


def reboot_core_options(include_mode=True, include_fail_policy=True, count_help="reboot 压测循环次数"):
    """--mode / --count / --fail-policy / uart-cmd / script / crosslink."""
    parts = []
    if include_mode:
        parts.append(click.option(
            "--mode", type=click.Choice(["warm", "cold", "ac"]),
            default="warm", show_default=True, help="压测模式",
        ))
    parts.append(click.option("--count", type=int, default=5, show_default=True, help=count_help))
    if include_fail_policy:
        parts.append(click.option(
            "--fail-policy", type=click.Choice(["stop", "continue"]),
            default="continue", show_default=True, help="报错后停止或继续",
        ))
    parts.extend([
        click.option(
            "--uart-cmd", default=None,
            help="串口命令，多个用逗号分隔；末尾纯数字为超时如 'aer all 5'；默认附加 aer all",
        ),
        click.option(
            "--script", default=None, type=str,
            help="DUT 上执行的命令（可带参数）。首个程序路径不存在时按 basename 自动检索并复用参数",
        ),
        crosslink_option("不写则复用 job 的 crosslink；单独跑且未配置则不设置 fabric。每轮重启后按该配置 cs set"),
        click.option(
            "--lane-margin/--no-lane-margin", default=False, show_default=True,
            help="每轮 reboot 起来后收集 PCIe lane margin（comm/lane_margin_test.py；默认关闭；失败只告警）",
        ),
    ])
    return _compose(*parts)


def reboot_timing_options():
    """SSH/OS wait + power/PDU timings + switchinfo ignore flags."""
    return _compose(
        click.option("--ssh-timeout", type=int, default=_sd("ssh_timeout", 30), show_default=True,
                     help="SSH 连接/认证阶段超时（秒）"),
        click.option("--cmd-timeout", type=int, default=_sd("cmd_timeout", 120), show_default=True,
                     help="远程命令执行超时（秒）"),
        click.option("--wait-os-timeout", type=int, default=_sd("wait_os_timeout", 1800), show_default=True,
                     help="等待 OS 可用总超时（秒）"),
        click.option("--post-wait", type=int, default=_sd("post_wait", 15), show_default=True,
                     help="OS 起来后额外等待（秒）"),
        click.option("--switch-vendor", type=str, default=None, help="switchinfo vendor id"),
        click.option("--shutdown-grace", type=int, default=_sd("shutdown_grace", 480), show_default=True,
                     help="OS 软关机 + 硬关的总宽限窗口（秒）"),
        click.option("--shutdown-hardoff-at", type=int, default=_sd("shutdown_hardoff_at", None), show_default=True,
                     help="从第几秒开始允许触发 IPMI 硬关"),
        click.option("--ipmi-status-timeout", type=int, default=_sd("ipmi_status_timeout", 900), show_default=True,
                     help="ensure_power_status 硬超时（秒）"),
        click.option("--ac-settle-timeout", type=int, default=_sd("ac_settle_timeout", 600), show_default=True,
                     help="AC PDU ON 后等待 chassis 自行上电的最长窗口（秒），不发 power on"),
        click.option("--bmc-recover-timeout", type=int, default=_sd("bmc_recover_timeout", 300), show_default=True,
                     help="AC PDU ON 后等待 BMC 可达超时（秒）"),
        click.option("--pdu-off-wait", type=int, default=_sd("pdu_off_wait", 15), show_default=True,
                     help="PDU OFF 后等待掉电参考时长（秒）"),
        click.option("--pdu-on-min-stable", type=int, default=_sd("pdu_on_min_stable", 15), show_default=True,
                     help="AC PDU ON 后同状态稳定秒数"),
        click.option("--min-wait-off", type=int, default=_sd("min_wait_off", 15), show_default=True,
                     help="确认关机后最短保持秒数"),
        click.option("--consecutive-dead", type=int, default=_sd("consecutive_dead", 3), show_default=True,
                     help="host ping+ssh 连续失败轮数阈值"),
        click.option("--boot-id-settle", type=int, default=_sd("boot_id_settle", 20), show_default=True,
                     help="OS 起来后 boot_id 稳定观察秒数"),
        click.option("--ignore-mep-driver/--no-ignore-mep-driver", default=False, show_default=True,
                     help="对 MEP 设备跳过 driver 检查"),
        click.option("--ignore-gpu-link-speed/--no-ignore-gpu-link-speed", default=True, show_default=True,
                     help="默认忽略 GPU 链路组 current_speed；width 仍检查"),
        click.option("--ignore-link-speed/--no-ignore-link-speed", default=False, show_default=True,
                     help="忽略所有设备 current_speed；width 仍检查"),
        click.option("--switchinfo-speed-retries", type=int, default=_sd("switchinfo_speed_retries", 3),
                     show_default=True, help="仅 link speed 不一致时的重试次数"),
        click.option("--switchinfo-speed-retry-delay", type=int, default=_sd("switchinfo_speed_retry_delay", 30),
                     show_default=True, help="speed 重试间隔秒数"),
    )


# --- entry presets ---

def flash_wait_os_options():
    """烧录后拉起 OS 用到的等待参数（对应 job timings:）。"""
    return _compose(
        click.option("--ssh-timeout", type=int, default=_sd("ssh_timeout", 120), show_default=True,
                     help="烧录后 wait OS：SSH 超时（秒）"),
        click.option("--cmd-timeout", type=int, default=_sd("cmd_timeout", 40), show_default=True,
                     help="烧录后 wait OS：远程命令超时（秒）"),
        click.option("--wait-os-timeout", type=int, default=_sd("wait_os_timeout", 900), show_default=True,
                     help="烧录后等待 OS 可用总超时（秒）"),
        click.option("--post-wait", type=int, default=_sd("post_wait", 90), show_default=True,
                     help="烧录后 OS 起来再额外等待（秒）"),
    )


def flashfw_cli():
    # BMC + timings：烧录后 reboot_and_wait_os(after_flash) 需要；workflow/job 的 bmc:/timings: 会灌进来
    return _compose(
        host_credentials(),
        bmc_arguments(),
        tool_uart_options(),
        flash_options(git_or_svn_default=None),
        flash_wait_os_options(),
    )


def flashfw_inband_cli():
    """带内 dl fw + toggle fw；once=FUN_010，cycle=FUN_011。"""
    return _compose(
        host_credentials(),
        bmc_arguments(),
        tool_uart_options(),
        flash_options(git_or_svn_default="svn"),
        flash_wait_os_options(),
        click.option(
            "--mode",
            type=click.Choice(["once", "cycle"]),
            default="once",
            show_default=True,
            help="once=刷待测版本一次；cycle=新旧版本互刷。"
                 "不写 --fw-tar/--fw-image-path* 时新版本从 SVN 拉最新包",
        ),
        click.option(
            "--cycles",
            type=int,
            default=5,
            show_default=True,
            help="mode=cycle 时的互刷轮数（每轮先旧后新交替；结束强制停在新版本）",
        ),
        click.option(
            "--old-fw-tar",
            default=None,
            type=str,
            help="旧版本压缩包（可选）。不写则从 SVN 选待测版本的前一个更旧版本",
        ),
    )


def reboot_cli():
    return _compose(
        host_credentials(), bmc_arguments(), pdu_arguments(),
        tool_uart_options(),
        reboot_core_options(include_mode=True, include_fail_policy=True, count_help="循环次数"),
        reboot_timing_options(),
        click.option(
            "--skip-init/--no-skip-init",
            default=None,
            help="跳过 initialize_host。默认：若环境变量 WORKFLOW_RUN_DIR 下已有 "
                 "switchinfo_std.json（当次 workflow 一级目录）则自动跳过",
        ),
    )


def lane_margin_cli():
    """Standalone PCIe lane-margin run (comm/lane_margin_test.py).

    ``--tool`` 与 flashfw/reboot 相同：包名 / zip / DUT 上 diagnostics 绝对路径。
    """
    return _compose(
        host_credentials(),
        click.option(
            "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
            help="Diagnostics 包名、zip 路径，或 DUT 上 diagnostics 绝对路径（与 reboot 共用）",
        ),
        click.option(
            "--local", is_flag=True, default=False,
            help="在本机（DUT）直接跑，不经 SSH（不上传 zip；--tool 须为本机/DUT 已有路径）",
        ),
        click.option(
            "--timeout", type=int, default=120, show_default=True,
            help="lm 串口单次等待上限秒（出表后提前结束；211 DSP 实测约 60s）",
        ),
        click.option(
            "--count", type=int, default=1, show_default=True,
            help="独立 lane margin 测试次数；>1 时结果落在当次目录 iter_1..iter_N/",
        ),
        click.option(
            "--output", default=None,
            help="结果目录（默认 artifacts/logs/lane_margin/lane_margin[_<ip>]_<stamp>/）",
        ),
        click.option(
            "--parallel/--no-parallel", default=None,
            help="Switch 间并发：默认串口 lm 并发、带内 rxm 串行；可强制开/关",
        ),
        click.option(
            "--stid", type=int, default=None, help="只测指定 station",
        ),
        click.option(
            "--port", type=int, default=None, help="只测指定 diagnostics port",
        ),
        crosslink_option(
            "不写则默认 auto。开测前若 fabric 未设置，先按该配置 cs set。"
            "默认 auto 时，cs get 没有可用 port 则忽略；cs set 失败仍失败"
        ),
    )


def gpu_perf_cli():
    """Standalone GPU perf (gpu_perf/run_gpu_perf.py).

    ``--tool`` 与 reboot 相同，用于 fabric/crosslink 的 diagnostics。
    """
    return _compose(
        host_credentials(),
        click.option(
            "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
            help="Diagnostics 包名、zip 或 DUT 绝对路径（写入 tools.json diag_home）",
        ),
        click.option(
            "--local", is_flag=True, default=False,
            help="在本机（GPU 机）直接跑，不经 SSH",
        ),
        click.option(
            "--quick", is_flag=True, default=False,
            help="短测（约数分钟；完整跑约 1–2 小时）",
        ),
        click.option(
            "--scenarios", default="sw4,nofabric,fabric", show_default=True,
            help="场景：sw4,nofabric,fabric",
        ),
        click.option(
            "--vendor", default="",
            help="nvidia 或 enflame；空则本机自动识别",
        ),
        click.option(
            "--no-fabric", is_flag=True, default=False,
            help="不设置 fabric，跳过 fabric 场景",
        ),
        click.option(
            "--crosslink", default=None,
            help='不写则默认 auto。开测前先检查 fabric，已设置则不改；未设置时按 cs get 选口。可写 crosslink.json 或六个整数如 "0 20 0 1 4 0"',
        ),
        click.option(
            "--pcie-theory-pct", type=float, default=65.0, show_default=True,
            help="合格线占该卡链路最小 speed cap 理论带宽的百分比，如 65",
        ),
        click.option(
            "--remote-dir", default="/home/gpu_perf", show_default=True,
            help="远端部署目录（非 --local）",
        ),
        click.option(
            "--timeout", "run_timeout", type=int, default=14400, show_default=True,
            help="整次 GPU 性能测试超时秒数",
        ),
    )


def switch_stress_cli():
    """Dual-Switch 8-GPU fabric stress (switch_stress/ from /autotest/switch_stress)."""
    return _compose(
        host_credentials(),
        click.option(
            "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
            help="Diagnostics 包名/zip/DUT 路径（传给 run_suite --diag）",
        ),
        click.option(
            "--list", "list_cases", is_flag=True, default=False,
            help="只打印全部用例后退出，不连主机",
        ),
        click.option(
            "--local", is_flag=True, default=False,
            help="在本机（GPU 机）直接跑，不经 SSH",
        ),
        click.option(
            "--priority", default="P0", show_default=True,
            help="默认 P0 只跑 Switch 压测。P0,P1,P2 或 all 跑对应优先级的全部用例",
        ),
        click.option(
            "--case", default="",
            help="只跑这些编号（逗号分隔），覆盖 --priority",
        ),
        click.option("--no-deps", is_flag=True, default=False, help="不自动补依赖用例"),
        click.option("--stress", type=int, default=0, show_default=True, help="加长并发压测秒数"),
        click.option("--soak", type=int, default=0, show_default=True, help="TC-P0-08 压测秒数"),
        click.option("--bytes", "bytes_size", default="256M", show_default=True, help="P2P 拷贝大小"),
        crosslink_option("不写则本入口不配置 fabric。写 auto 则开跑前自动选口并 cs set。fabric 已设置则不改"),
        click.option(
            "--no-fabric", is_flag=True, default=False,
            help="无 fabric：不调 diagnostics，TC-P0-05 不按同 Switch 比例判失败",
        ),
        click.option("--fabric-links", type=int, default=None, help="fabric 条数覆盖"),
        click.option("--diag-index", type=int, default=0, show_default=True, help="diagnostics -i"),
        click.option(
            "--remote-dir", default="/home/switch_stress", show_default=True,
            help="远端部署目录（非 --local）",
        ),
        click.option("--extra", default="", help="透传给 run_suite.py 的额外参数"),
        click.option(
            "--timeout", "run_timeout", type=int, default=14400, show_default=True,
            help="远端整次运行超时秒数",
        ),
    )


def net_perf_cli():
    """NIC bandwidth/latency (net_perf/ from /autotest/net_perf_test)."""
    return _compose(
        host_credentials(),
        click.option(
            "--mode", "net_mode", default="net", show_default=True,
            type=click.Choice(["net", "ib"]),
            help="net=以太网 iperf3/sockperf；ib=InfiniBand perftest",
        ),
        click.option(
            "--local", is_flag=True, default=False,
            help="在本机（网卡机）直接跑，不经 SSH（通常需 root）",
        ),
        click.option(
            "--bdf", default=None,
            help="指定 BDF：单口、或一对 a,b；多对用分号 a,b;c,d。不写则按网线自动配对整机网卡",
        ),
        click.option(
            "--require-switch-link/--no-require-switch-link", default=False, show_default=True,
            help="仅当 switch 下至少两块网卡链路连通时才开跑，否则 SKIP。开跑后仍由脚本扫整机网卡",
        ),
        click.option("--duration", type=int, default=None, help="功能测试带宽秒数"),
        click.option("--stress", type=int, default=None, help="压测秒数；0 不压测"),
        click.option("--mps", default=None, help="512 或 keep"),
        click.option("--mtu", default=None, help="仅 net：MTU 或 keep"),
        click.option("--parallel", type=int, default=None, help="仅 net：iperf3 流数"),
        click.option(
            "--proto", default=None,
            type=click.Choice(["all", "tcp", "udp"]),
            help="仅 net：协议",
        ),
        click.option("--size", default=None, help="仅 ib：消息大小如 512K"),
        click.option(
            "--remote-dir", default="/home/net_perf", show_default=True,
            help="远端部署目录（非 --local）",
        ),
        click.option(
            "--extra", default="",
            help="追加透传给 perf_test.sh 的参数整串",
        ),
        click.option(
            "--timeout", "run_timeout", type=int, default=7200, show_default=True,
            help="远端整次运行超时秒数",
        ),
    )


def lt_stress_cli():
    """LT loop / mixed / multi stress (lt_stress/ from lt_loop_mix_stress)."""
    from lt_stress.remote_runner import SUITES, SUITE_ORDER

    return _compose(
        host_credentials(),
        click.option(
            "--suite", default="lt_loop", show_default=True,
            help=f"压测套件：{' / '.join(SUITES)}；"
                 f"mixed_stress_all=正常+杀进程串行；逗号分隔集合；all={'+'.join(SUITE_ORDER)}。"
                 "工程级串行请用 run --job comm/config/workflow_sanitytest.yaml",
        ),
        click.option(
            "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
            help="仅 diagnostics：包名/zip/路径 → tool_resolve → DIAG_HOME；"
                 "不必再把 diagnostics 路径透传给套件。其它工具短名由 DUT 上 tool_resolve 补全",
        ),
        click.option(
            "--local", is_flag=True, default=False,
            help="在本机（DUT）直接跑，不经 SSH",
        ),
        click.option(
            "--remote-dir", default="/home/lt_stress", show_default=True,
            help="远端部署根目录",
        ),
        crosslink_option(
            "不写则不向套件注入。mixed_stress 和 multi_stress 需要 fabric 时再写 auto、json 或六个整数"
        ),
        click.option(
            "--companion", default="auto", show_default=True,
            type=click.Choice(["auto", "require"]),
            help="auto：有盘或可打流网口才并行，缺设备仍只跑 GPU。"
                 "require：GPU、NVMe、网卡都必测，缺清单或设备记 ERROR",
        ),
        click.option(
            "--resource-inventory", "resource_inventory", default="",
            help="DUT 资源清单路径。require 模式默认读 DUT_RESOURCE_INVENTORY、"
                 "当次 workflow 目录或 comm/config/dut_resources.yaml",
        ),
        click.option(
            "--extra", default="",
            help="透传给套件的参数整串（兼容旧用法）。推荐直接在命令末尾写套件参数，"
                 "如 --plan scenario --duration 3600 --no-burn",
        ),
    )


def timing_kwargs_from_params(**kwargs):
    """Pick timing keys for _build_timings from a click callback kwargs dict."""
    keys = (
        "shutdown_grace", "shutdown_hardoff_at", "ipmi_status_timeout",
        "wait_os_timeout", "ac_settle_timeout", "bmc_recover_timeout",
        "pdu_off_wait", "pdu_on_min_stable", "min_wait_off",
        "consecutive_dead", "boot_id_settle",
        "switchinfo_speed_retries", "switchinfo_speed_retry_delay",
    )
    return {k: kwargs[k] for k in keys if k in kwargs}
