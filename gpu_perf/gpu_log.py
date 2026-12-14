# -*- coding: utf-8 -*-
"""GPU 性能测试控制台/日志辅助：启动横幅、START_LINES 与 logger 构建。

从 ``gpu_perf/run_gpu_perf.py`` 抽出的一组无副作用辅助（仅依赖标准库
``os`` / ``sys`` / ``logging``）。``run_gpu_perf`` 以 ``from ... import *``
再导出这些名字，既有调用点保持不变。

DUT 单文件部署时随 ``run_gpu_perf.py`` 一起上传（见 remote_runner 上传清单）。
"""
from __future__ import annotations

import logging
import os
import sys

__all__ = [
    "Log",
    "START_LINES",
    "announce",
    "host_name",
    "banner",
    "save_start_lines",
    "setup_logger",
]


class Log(object):
    def __init__(self, path):
        self.path = path
        self.fh = open(path, "w", encoding="utf-8", newline="\n")

    def write(self, text):
        if text and not text.endswith("\n"):
            text += "\n"
        self.fh.write(text)
        self.fh.flush()

    def close(self):
        self.fh.close()


START_LINES = []


def announce(text=""):
    START_LINES.append(text)
    sys.stdout.write(text + "\n")
    try:
        sys.stdout.flush()
    except Exception:
        pass


def host_name():
    if hasattr(os, "uname"):
        try:
            return os.uname().nodename or "unknown"
        except OSError:
            pass
    return "unknown"


def banner(title, rows, mark="="):
    bar = mark * 64
    announce(bar)
    announce("  %s" % title)
    for label, value in rows:
        announce("  %s    %s" % (label, value))
    announce(bar)
    announce("")


def save_start_lines(logger):
    for text in START_LINES:
        record = logger.makeRecord(logger.name, logging.INFO, __file__, 0, text, (), None)
        for handler in logger.handlers:
            if isinstance(handler, logging.FileHandler):
                handler.handle(record)


def setup_logger(log_path):
    # 与 reboot comm/logger.py 统一格式，避免入口日志跳变。
    logger = logging.getLogger("gpu_perf")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(lineno)d - %(message)s"
    )
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger
