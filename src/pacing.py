"""pacing: 拟人化节奏（间隔分布 / 出勤 / 每日配额 / 播放时长）

为什么需要这个模块（2026-12-03 行为审查结论）：

- 脚本的典型指纹不是「没有随机」，而是「随机得太窄」。
  原先 `U(15, 20)` 的间隔，取对数后 σ ≈ 0.086；真人日志 σ ≈ 0.5~0.9。
  检测器里 KS 有盲区（σ=0.057 的会话 KS p 仍可到 0.83），σ 没有。
- 第二个指纹是「结构恒定」：每天满额、天天出勤、每首 0 秒播完。
  这些不是随机数能修饰的，要靠「允许自己少做、漏做、做一半」。

本模块只负责"节奏"，不碰加密与接口。所有参数走 `humanize` 配置块，
可整块关掉（`enabled: false`）回到原来的固定窗口行为。
"""
import hashlib
import math
import random
from datetime import date
from typing import Optional

# 默认值 = 2026-12-03 审查后的「平衡档」，实测（23 天 × 5 个随机种子）
# 检测分 14~22（低/灰区边界），原实现是 80.9（高度疑似）。
# 间隔中位 150 s / σ0.75，每天 5~8 首，出勤 82%，播放≈歌曲时长 60%~95%。
DEFAULTS = {
    "enabled": True,
    # 间隔：对数正态（median 决定量级，sigma 决定"人味"，0.5~0.7 是真人区间）
    "interval_median": 150.0,
    "interval_sigma": 0.75,
    # 长停顿：走神 / 切后台 / 接电话
    "long_pause_prob": 0.08,
    "long_pause_min": 180.0,
    "long_pause_max": 900.0,
    # 每日配额
    "daily_min": 5,
    "daily_max": 8,
    # 出勤率：按 (账号, 日期) 做确定性抽样，保证同一天重跑结论一致
    "attend_rate": 0.82,
    # 播放时长（秒）：PLAY_START 与 PLAY_END 之间真实等待
    "play_seconds_min": 60.0,
    "play_seconds_max": 150.0,
    # 行为概率
    "comment_prob": 0.4,
    "sync_yun_circle_prob": 0.3,
}


class Pacing:
    """节奏引擎。rng 可注入，便于测试复现。"""

    def __init__(self, config: Optional[dict] = None, rng: Optional[random.Random] = None):
        cfg = {**DEFAULTS}
        for k, v in (config or {}).items():
            if k in cfg and v is not None:
                cfg[k] = v
            elif k not in cfg:
                cfg[k] = v
        self.cfg = cfg
        self.rng = rng or random.Random()

    # ---------- 开关 ----------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    # ---------- 间隔 ----------
    def interval(self) -> float:
        """下一次评分前的等待秒数：对数正态 + 稀疏长尾。"""
        if not self.enabled:
            return 0.0
        median = float(self.cfg["interval_median"])
        sigma = float(self.cfg["interval_sigma"])
        gap = self.rng.lognormvariate(0.0, sigma) * median
        # 下限保护：避免偶发 1 s 间隔（真人也极少连续两次秒点）
        gap = max(gap, median * 0.25)
        if self.rng.random() < float(self.cfg["long_pause_prob"]):
            gap += self.rng.uniform(
                float(self.cfg["long_pause_min"]), float(self.cfg["long_pause_max"])
            )
        return gap

    # ---------- 每日配额 ----------
    def daily_quota(self) -> int:
        """今天打算评几首。

        85% 概率落在 [daily_min, daily_max]；15% 概率"今天没心情"只做 2~4 首。
        后者是真人晨昏线里最常见的样子——想起来才开，听两首就关。
        """
        if not self.enabled:
            return 20
        if self.rng.random() < 0.15:
            return self.rng.randint(2, 4)
        return self.rng.randint(int(self.cfg["daily_min"]), int(self.cfg["daily_max"]))

    # ---------- 出勤 ----------
    def should_run_today(self, name: str, today: Optional[date] = None) -> bool:
        """今天是否出勤。

        用 (账号名, 日期) 做哈希 → 确定性的均匀抽样：
        - 同一账号同一天重跑，结论一致（不会靠重试"刷出"出勤）；
        - 跨账号、跨天相互独立。
        关掉 humanize 时永远出勤（保持旧行为）。
        """
        if not self.enabled:
            return True
        rate = float(self.cfg["attend_rate"])
        if rate >= 1.0:
            return True
        if rate <= 0.0:
            return False
        d = today or date.today()
        seed = f"{name}:{d.isoformat()}".encode("utf-8")
        u = int.from_bytes(hashlib.sha256(seed).digest()[:8], "big") / 2**64
        return u < rate

    # ---------- 播放 ----------
    def play_seconds(self, work: Optional[dict] = None) -> float:
        """这首"听了多久"。

        优先用作品自带时长（`duration` 毫秒）的 60%~95%，模拟"听完再评"；
        拿不到时长时退回配置区间。上限 320 s，避免长曲把单次运行拖爆。
        """
        if not self.enabled:
            return 0.0
        dur_ms = 0
        if work:
            try:
                dur_ms = int(work.get("duration") or work.get("dt") or 0)
            except (TypeError, ValueError):
                dur_ms = 0
        if dur_ms > 30_000:
            secs = self.rng.uniform(0.6, 0.95) * dur_ms / 1000.0
            return min(secs, 320.0)
        return self.rng.uniform(
            float(self.cfg["play_seconds_min"]), float(self.cfg["play_seconds_max"])
        )

    # ---------- 概率行为 ----------
    def chance(self, key: str) -> bool:
        """按配置概率返回真/假（如 comment_prob、sync_yun_circle_prob）。"""
        if not self.enabled:
            return True
        return self.rng.random() < float(self.cfg.get(key, 1.0))

    # ---------- 估算（用于 --report / 文档）----------
    def expected_interval(self) -> float:
        m = float(self.cfg["interval_median"])
        p = float(self.cfg["long_pause_prob"])
        pause_mid = (float(self.cfg["long_pause_min"]) + float(self.cfg["long_pause_max"])) / 2
        return m + p * pause_mid

    def theoretical_log_sigma(self) -> float:
        """纯间隔部分的对数正态 σ（长尾会把实测 σ 推高，此处只作理论值）。"""
        return float(self.cfg["interval_sigma"])


def from_config(config: dict) -> Pacing:
    """从账号配置构造：account["humanize"] 优先，其次沿用顶层 wait_time_* 兼容旧配置。"""
    block = dict(config.get("humanize") or {})
    if "enabled" not in block:
        # 老配置没有 humanize 块时默认开启（本次修复的目的就是开启），
        # 想回退旧行为请显式写 {"enabled": false}
        block["enabled"] = True
    if "interval_median" not in block and config.get("wait_time_min"):
        block.setdefault(
            "interval_median", (float(config["wait_time_min"]) + float(config["wait_time_max"])) / 2
        )
    return Pacing(block)


def _sanity():
    """手工 sanity check：python -m src.pacing"""
    p = Pacing()
    gaps = [p.interval() for _ in range(5000)]
    logs = [math.log(g) for g in gaps]
    mean = sum(logs) / len(logs)
    sigma = (sum((x - mean) ** 2 for x in logs) / len(logs)) ** 0.5
    print(f"median≈{sorted(gaps)[len(gaps) // 2]:.1f}s  logσ≈{sigma:.3f}  "
          f"max≈{max(gaps):.0f}s  quota={p.daily_quota()}")


if __name__ == "__main__":
    _sanity()
