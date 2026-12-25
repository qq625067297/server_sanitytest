#!/usr/bin/env python3
import os
import json

from .result_model import (
    ERROR_INFO_KEYS,
    START_BANNER, ITERATION_BANNER, RESULT_BANNER, SUMMARY_BANNER,
    FINAL_SUMMARY_BANNER, BANNER_END,
    normalize_iteration_result,
    summarize_failure_events,
)
from .remote_checks import fetch_remote_error_info, build_iteration_error_summary, get_log_dir_path

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__('sys').path:
    __import__('sys').path.insert(0, _comm_dir)

from comm.logger import setup_logger as utils_setup_logger, get_log_file as utils_get_log_file
from comm.filemanager import read_data_file as utils_read_data_file, save_data_file as utils_save_data_file
from comm.paths import get_logs_dir


def setup_logger(info):
    logger = utils_setup_logger('reboot', sub_dir=info, log_dir=os.path.join(get_logs_dir(), 'reboot'))
    return logger


def log_mode_host(logger, tag, host):
    logger.info(f"MODE: {tag}; HOST: {host}")


def _format_start_banner(label, width=109):
    """Center ``label`` in a ===== line (same width as START_BANNER)."""
    text = str(label or "").strip() or "run start"
    if len(text) >= width:
        return text
    pad = width - len(text)
    left = pad // 2
    right = pad - left
    return ("%s%s%s" % ("=" * left, text, "=" * right))


def log_run_header(logger, title="reboot stress test start", banner=None, **fields):
    """Emit a clear run header before any reboot/power/flash action.

    sanitytest historically called initialize_host (reboot) before START_BANNER,
    so the log opened with an SSH-fail-on-reboot line and looked abrupt.

    ``banner`` defaults to reboot START_BANNER only when ``title`` is the reboot
    banner text. Other entries that pass their own title get a matching banner,
    so a crosslink or net_perf log is not labeled as reboot stress.
    """
    if banner is None:
        if str(title or "").strip() in ("", "reboot stress test start"):
            banner = START_BANNER
        else:
            banner = _format_start_banner(title)
    elif banner and "=" not in str(banner):
        # Short label → full ===== line
        banner = _format_start_banner(banner)
    logger.info(banner)
    logger.info(title)
    ordered = [
        "mode", "host", "count", "fail_policy",
        "bmc_ip", "pdu_ip", "pdu_ports",
        "diag_tools", "diag_zip", "switch_vendor",
        "uart1", "uart2", "uart3", "uart4", "script", "crosslink",
        "ssh_timeout", "cmd_timeout", "wait_os_timeout", "post_wait",
    ]
    seen = set()
    for key in ordered:
        if key not in fields:
            continue
        seen.add(key)
        val = fields.get(key)
        if val is None or val == "":
            continue
        logger.info(f"  {key}: {val}")
    for key, val in fields.items():
        if key in seen or val is None or val == "":
            continue
        logger.info(f"  {key}: {val}")
    logger.info(BANNER_END)


def _value_is_empty(v):
    if v is None:
        return True
    if isinstance(v, str):
        return v == ""
    if isinstance(v, (int, float, bool)):
        return v == 0
    if isinstance(v, (list, tuple, set)):
        if len(v) == 0:
            return True
        return all(_value_is_empty(x) for x in v)
    if isinstance(v, dict):
        if len(v) == 0:
            return True
        return all(_value_is_empty(x) for x in v.values())
    return False


def _filtered_dict(d):
    if not isinstance(d, dict):
        return d
    out = {}
    for k, v in d.items():
        if _value_is_empty(v):
            continue
        if isinstance(v, dict):
            sub = _filtered_dict(v)
            if not sub:
                continue
            out[k] = sub
        elif isinstance(v, (list, tuple)):
            sub = []
            for x in v:
                if isinstance(x, dict):
                    f = _filtered_dict(x)
                    if f:
                        sub.append(f)
                elif not _value_is_empty(x):
                    sub.append(x)
            if not sub:
                continue
            out[k] = sub if isinstance(v, list) else type(v)(sub)
        else:
            out[k] = v
    return out


def _pp_value(v, indent=2):
    fv = _filtered_dict(v) if isinstance(v, dict) else v
    if isinstance(fv, (list, tuple)):
        fv = [_filtered_dict(x) if isinstance(x, dict) else x for x in fv]
        fv = [x for x in fv if not _value_is_empty(x)]
    try:
        if isinstance(fv, (dict, list, tuple)):
            return json.dumps(fv, ensure_ascii=False, sort_keys=isinstance(fv, dict), indent=indent)
    except Exception:
        pass
    return str(fv)


def _format_detail_block(title, detail):
    if detail is None:
        return None
    if isinstance(detail, dict):
        cleaned = _filtered_dict(detail)
        if not cleaned:
            return None
        lines = [f"  {title}:"]
        keys = list(cleaned.keys())
        for k in keys:
            v = cleaned.get(k)
            pretty = _pp_value(v, indent=4)
            if "\n" in pretty:
                lines.append(f"    {k}:")
                for sub in pretty.splitlines():
                    lines.append(f"    {sub}")
            else:
                lines.append(f"    {k}: {pretty}")
        return "\n".join(lines)
    else:
        pretty = _pp_value(detail, indent=2)
        if "\n" in pretty:
            return f"  {title}:\n    " + "\n    ".join(pretty.splitlines())
        return f"  {title}: {pretty}"


def _format_error_summary_lines(iter_summary):
    if not isinstance(iter_summary, dict):
        return None
    cleaned = _filtered_dict(iter_summary)
    out_lines = []
    top_keys = [k for k in ("status", "stage", "code", "message", "rc", "duration_secs") if k in cleaned]
    if top_keys:
        out_lines.append("  iter_summary top:")
        for k in top_keys:
            out_lines.append(f"    {k}: {cleaned.pop(k)}")
    list_keys = [k for k in cleaned.keys() if isinstance(cleaned.get(k), list)]
    filled = [(k, cleaned[k]) for k in list_keys]
    if filled:
        out_lines.append("  iter_summary non-empty errors:")
        for k, items in filled:
            out_lines.append(f"    {k} (count={len(items)}):")
            for idx, item in enumerate(items):
                pretty = _pp_value(item, indent=6)
                for i, sub in enumerate(pretty.splitlines()):
                    prefix = f"      [{idx}] " if i == 0 else "          "
                    out_lines.append(prefix + sub)
    other_exclude = {"failure_result"}
    other_keys = sorted([k for k in cleaned.keys() if k not in list_keys and k not in other_exclude])
    if other_keys:
        out_lines.append("  iter_summary other:")
        for k in other_keys:
            pretty = _pp_value(cleaned[k], indent=4)
            if "\n" in pretty:
                out_lines.append(f"    {k}:")
                for sub in pretty.splitlines():
                    out_lines.append(f"    {sub}")
            else:
                out_lines.append(f"    {k}: {pretty}")
    all_list_keys = [k for k in iter_summary.keys() if isinstance(iter_summary.get(k), list)]
    clean_count = sum(1 for k in all_list_keys if _value_is_empty(iter_summary.get(k)))
    if clean_count:
        out_lines.append(f"  iter_summary clean categories: {clean_count} categories clean")
    return out_lines or None


def log_error_occurrence_summary(logger, error_counts, uart_count):
    non_zero = []
    for key in ERROR_INFO_KEYS:
        cnt = error_counts.get(key, 0)
        if cnt:
            non_zero.append((key, cnt))
    if non_zero or uart_count:
        header = f"{'category':<30s} {'count':>6s}"
        sep = "-" * 38
        logger.error("error_occurrence_summary:")
        logger.error(header)
        logger.error(sep)
        for key, cnt in non_zero:
            logger.error(f"{key:<30s} {cnt:>6d}")
        if uart_count:
            logger.error(f"{'uart_ce':<30s} {uart_count:>6d}")
        logger.error(sep)
        total = sum(c for _, c in non_zero) + (uart_count or 0)
        logger.error(f"{'total_error_hits':<30s} {total:>6d}")
    else:
        logger.info("error_occurrence_summary: clean (all 0)")


def get_error_summary_path(logger):
    return os.path.join(get_log_dir_path(logger), "error_msg_summary.json")


def load_error_summary(logger):
    return utils_read_data_file(get_error_summary_path(logger)) or {}


def save_error_summary(logger, data):
    utils_save_data_file(data, get_error_summary_path(logger))


def log_json_data(logger, title, data):
    if data:
        logger.info(f"{title}: {json.dumps(data, indent=4, ensure_ascii=False, sort_keys=True)}")


def check_error_logs(logger):
    error_summary_path = get_error_summary_path(logger)
    if not os.path.exists(error_summary_path):
        # No file means no iteration wrote any error summary — treat as clean.
        logger.info(f"error_msg_summary not present (clean): {error_summary_path}")
        return {k: 0 for k in ERROR_INFO_KEYS}
    data = load_error_summary(logger)
    counts = {k: 0 for k in ERROR_INFO_KEYS}
    if not isinstance(data, dict):
        return counts
    for _, item in data.items():
        if not isinstance(item, dict):
            continue
        for k in ERROR_INFO_KEYS:
            v = item.get(k)
            if isinstance(v, (list, tuple)):
                if len(v):
                    counts[k] += 1
            elif not _value_is_empty(v):
                counts[k] += 1
    return counts


def _iter_summary_is_meaningful(result, iter_summary):
    """迭代只有「成功 + 全空错误列表」时，才视为空壳，不写入 error_msg_summary。

    以下任一情况都算「有意义」——要写：
    * result rc != 0（失败本就该记）
    * 任意 ERROR_INFO_KEYS 非空
    * duration_secs 之外存在其它非 list/非 error_info_key 的非空字段
    """
    if result is None or result.get("rc", 0) != 0:
        return True
    if not isinstance(iter_summary, dict):
        return False
    for k, v in iter_summary.items():
        if k == "duration_secs":
            continue
        if k in ERROR_INFO_KEYS:
            if isinstance(v, (list, tuple)):
                if len(v):
                    return True
                continue
            if not _value_is_empty(v):
                return True
        elif not _value_is_empty(v):
            return True
    return False


def check_serial_logs(logger, expected_strings=None):
    if expected_strings is None:
        try:
            from .remote_checks import SERIAL_CE_SUBSTRING
            expected_strings = SERIAL_CE_SUBSTRING
        except Exception:
            expected_strings = "Receiver Correctable Error:"
    log_file = utils_get_log_file(logger)
    data = utils_read_data_file(log_file, formate='txt')
    aer_logs = [line for line in data if expected_strings in line]
    return aer_logs


def log_failure_event_summary(logger, events):
    error_code_summary, error_stage_summary = summarize_failure_events(events)
    if not error_code_summary:
        logger.info("failure_event_summary: no failure events")
        return error_code_summary, error_stage_summary
    logger.info("failure_event_summary by error_code:")
    for key in sorted(error_code_summary):
        logger.error(f"{key}: {error_code_summary[key]}")
    logger.info("failure_event_summary by stage:")
    for key in sorted(error_stage_summary):
        logger.error(f"{key}: {error_stage_summary[key]}")
    return error_code_summary, error_stage_summary


def log_final_run_summary(logger, run_summary):
    logger.info(FINAL_SUMMARY_BANNER)
    logger.info(f"success_total={run_summary['successes']}, fail_total={run_summary['failures']}, total={run_summary['count']}")
    error_code_summary = run_summary.get("error_code_summary") or {}
    if error_code_summary:
        logger.info("error_code_summary:")
        for key in sorted(error_code_summary):
            logger.error(f"{key}: {error_code_summary[key]}")
    else:
        logger.info("error_code_summary: none")
    logger.info(BANNER_END)


def log_iteration_start(logger, tag, host, i):
    logger.info(ITERATION_BANNER)
    logger.info(f"Iteration {i}: {tag} hosts --------------------------------------------------- [start]")
    log_mode_host(logger, tag, host)
    logger.info(ITERATION_BANNER)


def log_iteration_end(logger, tag, host, username, password, i, successes, failures, pre_rc, dmesg_summary=None, duration_secs=None, error_info_dict=None, error_info_fetched=False):
    result = normalize_iteration_result(pre_rc)
    status = "success" if result["rc"] == 0 else "fail"
    error_msg_sum_dict = load_error_summary(logger)
    error_info = error_info_dict if isinstance(error_info_dict, dict) else None
    if error_info is None and not error_info_fetched:
        try:
            error_info = fetch_remote_error_info(logger, host, username, password)
        except Exception as e:
            logger.error(f"collect error_info failed at iteration {i}: {e}")
    merged_remote_info = {}
    if isinstance(error_info, dict):
        merged_remote_info.update(error_info)
    if isinstance(dmesg_summary, dict):
        for k, v in dmesg_summary.items():
            if k in ERROR_INFO_KEYS and v:
                if isinstance(merged_remote_info.get(k), list):
                    merged_remote_info[k] = list(merged_remote_info[k]) + list(v)
                else:
                    merged_remote_info[k] = list(v) if isinstance(v, (list, tuple)) else [v]
    iter_summary = build_iteration_error_summary(result, merged_remote_info)
    if duration_secs is not None:
        try:
            iter_summary["duration_secs"] = round(float(duration_secs), 3)
        except Exception:
            pass
    if _iter_summary_is_meaningful(result, iter_summary):
        error_msg_sum_dict[str(i)] = iter_summary
        save_error_summary(logger, error_msg_sum_dict)
    else:
        clean = error_msg_sum_dict.pop(str(i), None)
        if clean is not None:
            save_error_summary(logger, error_msg_sum_dict)

    duration_line = ""
    if duration_secs is not None:
        try:
            d = float(duration_secs)
            hours = int(d // 3600)
            mins = int((d % 3600) // 60)
            secs = d - hours * 3600 - mins * 60
            if hours:
                duration_line = f", duration={hours}h{mins}m{secs:.3f}s"
            elif mins:
                duration_line = f", duration={mins}m{secs:.3f}s"
            else:
                duration_line = f", duration={secs:.3f}s"
        except Exception:
            duration_line = ""
    uart_logs = check_serial_logs(logger)
    logger.info(RESULT_BANNER.format(i=i))
    logger.info(f"Iteration {i}: {tag} stress Test ------------------------------------------- [{status}]{duration_line}")
    if status == "fail":
        logger.error(f"failure detail: stage={result.get('error_stage')}, code={result.get('error_code')}, rc={result.get('rc')}, message={result.get('error_message')}")
        detail_block = _format_detail_block("failure extra detail", result.get("detail"))
        if detail_block:
            for line in detail_block.splitlines():
                logger.error(line)
        if str(i) in error_msg_sum_dict:
            summary_lines = _format_error_summary_lines(error_msg_sum_dict[str(i)])
            if summary_lines:
                for line in summary_lines:
                    logger.error(line)
            else:
                logger.error(error_msg_sum_dict[str(i)])
    logger.info(BANNER_END)
    logger.info(SUMMARY_BANNER)
    log_mode_host(logger, tag, host)
    logger.info(f"success={successes}, fail={failures}")
    error_counts = check_error_logs(logger)
    log_error_occurrence_summary(logger, error_counts, len(uart_logs))
    logger.info(BANNER_END)


def log_error_message_summary(logger):
    log_json_data(logger, "error_msg_summary", load_error_summary(logger))
