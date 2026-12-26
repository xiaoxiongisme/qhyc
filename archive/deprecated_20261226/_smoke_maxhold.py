"""冒烟测试：验证 max_hold_bars 修复（持11年不平仓 部署隐患）。

构造一段「强单边上涨、无 >2*ATR 回撤」的合成序列：
- max_hold_bars=0  → 吊灯止损永不触发，应一直持仓（复现"持11年" pathology）
- max_hold_bars=30 → 每持仓超过 30 根强制平仓+再入场，不应有单笔持仓 > 30 根
"""
import numpy as np
# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.backtest.fusion_backtest import FusionBacktestParams
from app.strategies.fusion_signal import walk_fusion_states


def make_uptrend(n=300, slope=3.0, start=1000.0, noise=0.5):
    np.random.seed(7)
    c = np.array([start + slope * i + noise * np.random.randn() for i in range(n)], dtype=float)
    o = np.empty(n); h = np.empty(n); l = np.empty(n)
    for i in range(n):
        o[i] = c[i - 1] if i > 0 else c[i] - slope
        h[i] = max(o[i], c[i]) + 1.0
        l[i] = min(o[i], c[i]) - 1.0
    return o, h, l, c


def run(max_hold_bars):
    o, h, l, c = make_uptrend()
    p = FusionBacktestParams(
        ema_k=140, atr_n=14, ma_n=20, sl_atr=2.0, trail_atr=2.0, be_r=0.5,
        W=60, entry_mode="both_nm", cooldown_bars=3, max_bars=800,
        adx_min=0.0, fib_confl=False, add_max_lots=1,  # 隔离测试 max_hold 机制
        max_hold_bars=max_hold_bars,
    )
    htf = np.ones(len(c))  # 方向层恒多
    states = list(walk_fusion_states(o, h, l, c, htf, p))
    seq = [d["state"] for d in states]
    # 统计持仓段：state 连续为 1 的段长度
    holds = []
    cur = 0
    for s in seq:
        if s == 1:
            cur += 1
        else:
            if cur > 0:
                holds.append(cur)
            cur = 0
    if cur > 0:
        holds.append(cur)
    return seq, holds


def main():
    seq0, holds0 = run(0)
    entered0 = any(s == 1 for s in seq0)
    max_hold0 = max(holds0) if holds0 else 0
    last0 = seq0[-1]
    print(f"[max_hold_bars=0]  入场={entered0} 末态={last0} 持仓段数={len(holds0)} 最长持仓={max_hold0}根")

    seq1, holds1 = run(30)
    entered1 = any(s == 1 for s in seq1)
    max_hold1 = max(holds1) if holds1 else 0
    n_exits = len(holds1)
    print(f"[max_hold_bars=30] 入场={entered1} 持仓段数={n_exits} 最长持仓={max_hold1}根")

    ok = True
    if not entered0:
        print("FAIL: max_hold_bars=0 竟未入场（序列/参数问题）"); ok = False
    if entered0 and last0 != 1:
        print("FAIL: max_hold_bars=0 末态应为持仓(复现持11年)但末态!=1"); ok = False
    if entered0 and max_hold0 <= 30:
        print("FAIL: max_hold_bars=0 应长持仓(>30根)以复现 pathology"); ok = False
    if not entered1:
        print("FAIL: max_hold_bars=30 未入场"); ok = False
    if max_hold1 > 30:
        print(f"FAIL: max_hold_bars=30 仍出现 >30 根持仓 ({max_hold1})"); ok = False
    if n_exits < 2:
        print(f"FAIL: max_hold_bars=30 应多次强制平仓(段数>=2) 实际={n_exits}"); ok = False

    print("RESULT:", "PASS ✅" if ok else "FAIL ❌")


if __name__ == "__main__":
    main()
