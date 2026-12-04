"""按 src/pacing.py 的真实参数模拟 23 天行为日志，用 human-or-bot 预估检测分。

只做本地模拟，不联网、不碰账号。用途：
1. 改参数前先看「这样改会得多少分」；
2. 给审计报告提供可复现的预期值。

用法：
    python tools/simulate_pacing.py --out /tmp/sim_main --days 23
    cd ../human-or-bot && python -m humanorbot report /tmp/sim_main
"""
import argparse
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.pacing import from_config  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/sim_main")
    ap.add_argument("--days", type=int, default=23)
    ap.add_argument("--start", default="2026-11-07")
    ap.add_argument("--account", default="main")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--rate", type=float, default=None, help="覆盖出勤率")
    ap.add_argument("--median", type=float, default=None, help="间隔中位数（秒）")
    ap.add_argument("--sigma", type=float, default=None, help="间隔对数正态 σ")
    ap.add_argument("--nmin", type=int, default=None)
    ap.add_argument("--nmax", type=int, default=None)
    ap.add_argument(
        "--no-play",
        action="store_true",
        help="不写 PLAY_START/PLAY_END 行（复现旧日志：顺序类特征将不可测）",
    )
    args = ap.parse_args()

    block = {"enabled": True}
    if args.rate is not None:
        block["attend_rate"] = args.rate
    if args.median is not None:
        block["interval_median"] = args.median
    if args.sigma is not None:
        block["interval_sigma"] = args.sigma
    if args.nmin is not None:
        block["daily_min"] = args.nmin
    if args.nmax is not None:
        block["daily_max"] = args.nmax
    if args.seed is not None:
        import random

        block["_seed"] = args.seed
    pacing = from_config({"humanize": block})
    if args.seed is not None:
        import random

        pacing.rng = random.Random(args.seed)

    os.makedirs(args.out, exist_ok=True)
    for f in os.listdir(args.out):
        if f.endswith(".log"):
            os.remove(os.path.join(args.out, f))

    day0 = datetime.strptime(args.start, "%Y-%m-%d")
    idx = total = 0
    for d in range(args.days):
        cur = day0 + timedelta(days=d)
        if not pacing.should_run_today(args.account, cur.date()):
            continue
        idx += 1
        # 启动时刻：傍晚/夜里为主（真人作息），不固定到分钟
        hour = pacing.rng.choice([12, 19, 20, 20, 21, 21, 22, 23])
        t = cur.replace(hour=hour, minute=pacing.rng.randrange(60), second=pacing.rng.randrange(60))
        lines = [f"[{t:%Y-%m-%d %H:%M:%S}] [INFO] 今日目标 {pacing.daily_quota()} 首"]
        n = pacing.daily_quota()
        for i in range(n):
            # 每首耗时 = 播放等待 + 评分（曲终秒级打分）
            # 间隔发生在两首之间，因此第一首之前不计间隔（与 2026-12-04 的顺序一致）
            if i > 0:
                t += timedelta(seconds=pacing.interval())
            if not args.no_play:
                lines.append(f"[{t:%Y-%m-%d %H:%M:%S}] [DEBUG] 听歌上报（PLAY_START）成功")
            t += timedelta(seconds=pacing.play_seconds({"duration": pacing.rng.randint(180, 300) * 1000}))
            if not args.no_play:
                lines.append(f"[{t:%Y-%m-%d %H:%M:%S}] [DEBUG] 听歌上报（PLAY_END）成功")
                # 曲终到点评分的手速，和 report_listen() 里的 0.8~4s 对齐
                t += timedelta(seconds=pacing.rng.uniform(0.8, 4.0))
            lines.append(
                f"[{t:%Y-%m-%d %H:%M:%S}] [INFO] 「#{100000 + idx * 10 + i}」- 评分完成：{pacing.rng.randint(1, 5)}分"
            )
            total += 1
        lines.append(f"[{t:%Y-%m-%d %H:%M:%S}] [INFO] 本次完成 {n} 首，失败 0 首")
        with open(os.path.join(args.out, f"{cur:%Y%m%d}_{idx:03d}.log"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    print(f"模拟 {idx} 个会话 / {total} 条评分 → {args.out}")
    print(f"参数：间隔 median={pacing.cfg['interval_median']}s σ={pacing.cfg['interval_sigma']} "
          f"长尾={pacing.cfg['long_pause_prob']:.0%} 配额={pacing.cfg['daily_min']}~{pacing.cfg['daily_max']} "
          f"出勤={pacing.cfg['attend_rate']:.0%} 播放={pacing.cfg['play_seconds_min']}~{pacing.cfg['play_seconds_max']}s")


if __name__ == "__main__":
    main()
