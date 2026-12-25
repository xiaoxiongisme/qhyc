# -*- coding: utf-8 -*-
"""CL-20261226-11：守卫按域拆分后的等价源码聚合视图。

既有静态断言测试以「读取 guard_invariants.py 全文」的方式校验守卫函数体与
INVARIANTS 注册表；拆模块后函数体分布在各域模块，本函数提供与原单文件等价
的拼接文本，保证测试判据不稀释、不重写。
"""
from __future__ import annotations

from .common import guard_source  # noqa: F401
