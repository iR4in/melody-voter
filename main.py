#!/usr/bin/env python3
"""melody-voter: 网易云音乐合伙人自动化助手

运行：python main.py            # 执行每日任务
      python main.py --report  # 查看当前结算期达标进度

配置：复制 config/setting.example.json 为 config/setting.json 并填写 Cookie
"""
import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests

from src.ledger import Ledger, TARGET_POINTS
from src.pacing import from_config
from src.points import get_partner_points, query_pick_rights
from src.signer import ScoreEngine
from src.tasks import DailyTask, ExtraTask
from src.utils import Config, CookieValidator, Logger, Notifier


def _points_line(pts, target: int = TARGET_POINTS) -> str:
    """平台实计块（TG 报告用）：结论 + 进度条 + 还差；查询失败/None 返回空串"""
    if not pts or pts.get("integral") is None:
        return ""
    cur = pts["integral"]
    remaining = max(0, target - cur)
    pct = min(100, round(cur * 100 / target))
    filled = round(pct / 10)
    bar = "▓" * filled + "░" * (10 - filled)
    head = "🎉 已达标" if cur >= target else "📊 平台实计"
    return "\n".join(
        [f"{head}: {cur} / {target} 分（还差 {remaining}）", f"   [{bar}] {pct}%"]
    )


def run_account(account: dict, debug: bool = False):
    name = account.get("name", "default")
    logger = Logger(name)

    session = requests.Session()
    # requests 默认不发 Accept-Language / Accept-Encoding；补上基础头。
    # 不伪造 UA（默认 python-requests），Referer 仍按接口在调用处设置。
    session.headers.update(
        {
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        }
    )
    session.cookies.set("MUSIC_U", account.get("Cookie_MUSIC_U", ""))
    session.cookies.set("__csrf", account.get("Cookie___csrf", ""))

    config = {**account, "_debug": debug, "_comment_pool": account.get("comment_pool", [])}

    # 0. 节奏引擎（间隔分布 / 每日配额 / 出勤 / 播放时长）
    #    账号级 "humanize" 块优先；没写则用 src/pacing.py 的 DEFAULTS
    pacing = from_config(config)
    config["_pacing"] = pacing
    # 本轮已经过去几首（基础 + 额外共用）：第一首不产生间隔，之后每首之前产生
    config["_songs_this_run"] = 0
    if not pacing.enabled:
        logger.warning("[%s] humanize 已关闭：回到固定窗口 + 每日满额（机器指纹明显）" % name)

    cfg = Config()
    notifier = Notifier(cfg, logger)

    # 1. Cookie 校验
    ok, msg = CookieValidator(session, logger).validate()
    if not ok:
        logger.error(f"[{name}] {msg}")
        notifier.send(
            "melody-voter Cookie 失效，需重新扫码",
            f"{name}: {msg}\n\n"
            "请在本地运行 tools/login.py 扫码续命，\n"
            "并更新 Actions secret SETTING_JSON_B64",
        )
        return {"name": name, "error": msg}

    # 达标线：账号级 target_points 优先（账本报告与自动停止共用同一个值）
    target = int(account.get("target_points", TARGET_POINTS))
    ledger = Ledger(name=name, target=target)

    # 1.5 出勤：真人不会天天上线。按 (账号, 日期) 确定性抽样，
    #     同一天重跑结论一致（不会靠重试"刷出"出勤记录）。
    if not pacing.should_run_today(name):
        logger.info(f"[{name}] 今日休息（出勤率 {pacing.cfg['attend_rate']:.0%}，本次主动跳过）")
        notifier.send(
            f"melody-voter [{name}] 今日休息",
            "出勤抽样判定今天不上线（拟人化：真人会漏天）。\n"
            "明天会按同样的规则重新抽样。",
        )
        return {"name": name, "done": 0, "failed": 0, "skipped": "rest_day"}

    # 每日目标（默认 5~8 首；15% 概率只做 2~4 首），替代原来的固定 5+15
    quota = pacing.daily_quota()
    config["_daily_quota"] = quota
    logger.info(f"[{name}] 今日目标 {quota} 首（均值间隔 ≈{pacing.expected_interval():.0f}s）")

    # 2. 达标自动停止：本期积分 ≥ 达标线 → 不评分（防超额刷分触发风控）。
    #    新结算期平台清零后自动恢复，无需手动干预；积分查询失败时放行、不误停
    #    target 在上面已按账号配置解析（与 ledger 共用，避免两套口径）
    pts = get_partner_points(session, account.get("Cookie___csrf", ""), logger)
    cur = pts.get("integral") if pts else None
    if account.get("stop_at_target", True) and cur is not None and cur >= target:
        logger.info(f"[{name}] 本期积分 {cur}/{target} 已达标，自动停止评分（防超额刷分）")
        pts_line = _points_line(pts, target)
        notifier.send(
            f"melody-voter [{name}] 已达标，自动跳过",
            (pts_line + "\n\n" if pts_line else "")
            + "本日不评分（stop_at_target，防超额刷分）；新结算期积分清零后自动恢复\n\n"
            + ledger.print_report(),
        )
        return {"name": name, "done": 0, "failed": 0, "skipped": "target_reached", "integral": cur}

    # 3. 同日去重（先探测、快速失败）：账本已有今天完成记录 -> 不再向平台提交。
    #    同日重复评分调用会被平台批量拒（制造风控信号且白白烧 15s/首 的等待）；
    #    首次 run 全部失败时 done=0，不影响失败后的当天重试
    done_today = ledger.today_done()
    if done_today > 0:
        logger.info(f"[{name}] 今天已有 {done_today} 首完成记录，跳过评分（防同日重复提交）")
        skip_body = (
            f"账本显示今天已完成 {done_today} 首（更早的 run），本次不重复提交平台\n\n"
            + ledger.print_report()
        )
        pts_line = _points_line(pts, target)
        if pts_line:
            skip_body = pts_line + "\n\n" + skip_body
        notifier.send(f"melody-voter [{name}] 今日已完成，跳过", skip_body)
        return {"name": name, "done": 0, "failed": 0, "skipped": True}

    # 4. 评分引擎（权重策略 + 评论）
    engine = ScoreEngine(
        weights=account.get("score_weights"),
        jitter=account.get("jitter", True),
    )
    pick_score = engine.pick_score
    tags_cb = engine.tags_for

    # 乐评选取：当日不重复（重复模板是官方「恶意刷分」条款 #2 的目标特征；
    # 池 32 条 ≥ 每日 20 条，正常轮不到重复，池耗尽时兜底随机）
    used_comments = set()

    def comment_cb():
        if not (account.get("enable_comment", True) and config["_comment_pool"]):
            return ""
        # 真人不会每首都留评（默认 40% 概率，humanize.comment_prob）
        if not pacing.chance("comment_prob"):
            return ""
        pool = config["_comment_pool"]
        unused = [c for c in pool if c not in used_comments]
        pick = random.choice(unused) if unused else random.choice(pool)
        used_comments.add(pick)
        return pick

    # 5. 基础任务（get_tasks 只在 DailyTask.run 内部取一次，避免重复请求）
    daily = DailyTask(session, logger, config)
    daily_result = daily.run(pick_score, tags_cb, comment_cb)

    # 6. 额外任务（使用每日任务 task_id，新协议需要）
    extra = ExtraTask(session, logger, config)
    try:
        extra_result = extra.run(
            pick_score,
            tags_cb,
            comment_cb,
            task_id=daily_result.get("id", ""),
            remaining_quota=max(0, quota - daily_result.get("done", 0)),
        )
    except Exception as e:
        logger.error(f"额外任务失败: {e}")
        extra_result = {"type": "extra", "done": 0, "failed": 0}

    # pick-right 诊断探针（只读、失败静默）：为「大众分一致性」策略攒样本
    pr = query_pick_rights(session, account.get("Cookie___csrf", ""), logger)
    if pr is not None:
        logger.debug(f"pick-right 探针: {json.dumps(pr, ensure_ascii=False)[:500]}")

    total_done = daily_result.get("done", 0) + extra_result.get("done", 0)
    total_failed = daily_result.get("failed", 0) + extra_result.get("failed", 0)

    # 7. 记账 + 报告（结算期锚点与达标线均为 Ledger 内置常量，自动计算）
    if total_done or total_failed:
        ledger.record(total_done, total_failed, note="auto")
    logger.info(f"[{name}] 本次完成 {total_done} 首，失败 {total_failed} 首")
    logger.info(ledger.print_report())

    # 8. 本次获得分数：run 后平台积分 - run 前积分 = 真实差值（平台积分即时生效，实测可靠）。
    #    查询失败时降级为账本估算（标注估算）；计算无收获时省略该行
    pts_after = get_partner_points(session, account.get("Cookie___csrf", ""), logger)
    gained = None
    used_est = False
    if (
        pts
        and cur is not None
        and pts_after
        and pts_after.get("integral") is not None
        and cur < target
    ):
        diff = pts_after["integral"] - cur
        if diff > 0:
            gained = diff
        elif total_done > 0:
            gained = ledger.estimate_points(total_done)
            used_est = True
    elif total_done > 0:
        gained = ledger.estimate_points(total_done)
        used_est = True

    gained_line = ""
    if gained is not None and gained > 0:
        gained_line = f"本次获得 +{gained} 分" + ("（账本估算）" if used_est else "")

    done_line = f"本次完成 {total_done} 首，失败 {total_failed} 首"
    body_mid = done_line + (f"\n{gained_line}" if gained_line else "")
    report_body = body_mid + "\n\n" + ledger.print_report()
    # 平台实计用 run 后积分（报告发出时更贴近真实状态；查询失败退回 run 前值）
    pts_line = _points_line(pts_after or pts, target)
    if pts_line:
        report_body = pts_line + "\n\n" + report_body
    notifier.send(
        f"melody-voter [{name}] 每日报告 {(datetime.now() + timedelta(hours=8)):%Y-%m-%d}",
        report_body,
    )
    return {"name": name, "done": total_done, "failed": total_failed}


def notify_crash(acc: dict, exc: Exception):
    """运行抛异常时的 TG 兜底通知（python 层主动报，不依赖 workflow 失败邮件）"""
    try:
        cfg = Config()
        notifier = Notifier(cfg, Logger("crash"))
        notifier.send(
            f"melody-voter [{acc.get('name', '?')}] 运行异常",
            f"{type(exc).__name__}: {exc}",
        )
    except Exception as e2:
        print(f"异常通知也发送失败: {e2}")


def main():
    parser = argparse.ArgumentParser(description="melody-voter 网易云音乐合伙人自动化助手")
    parser.add_argument("--report", action="store_true", help="只打印当前结算期达标报告")
    parser.add_argument("--account", default="", help="只运行指定账号（name）")
    args = parser.parse_args()

    config = Config()
    debug = bool(config.global_get("debug", False))

    if args.report:
        for acc in config.accounts:
            ledger = Ledger(
                name=acc.get("name", "default"),
                target=int(acc.get("target_points", TARGET_POINTS)),
            )
            print(ledger.print_report(show_est=True))
            print()
        return

    targets = config.accounts
    if args.account:
        targets = [a for a in config.accounts if a.get("name") == args.account]
        if not targets:
            print(f"未找到账号: {args.account}")
            sys.exit(1)

    for acc in targets:
        try:
            run_account(acc, debug)
        except Exception as e:
            print(f"账号 {acc.get('name', '?')} 运行异常: {e}")
            notify_crash(acc, e)
        # 账号间随机间隔，降低批量关联风险
        if len(targets) > 1:
            delay = random.uniform(30, 90)
            print(f"等待 {delay:.0f}s 后处理下一账号...")
            time.sleep(delay)


if __name__ == "__main__":
    main()