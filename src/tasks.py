"""tasks: 每日基础任务 + 额外评分任务（v3 适配 2026-09 新协议）

新协议要点（实测确认）：
- 额外任务 evaluate 必须带 extraScore（小评分维度，来自 work.supportExtraEvaTypes）
- taskId 统一用每日任务的 task_id（不是空串）
- customTags 直接 "[]"（非 URL 编码）
- 需带 syncComment / source: "mp-music-partner"
"""
import json
import random
import time
from typing import List, Tuple

from .signer import Signer, weapi_encrypt
from .utils import work_ref

API = {
    "daily_task": "https://interface.music.163.com/api/music/partner/daily/task/get",
    "extra_list": "https://interface.music.163.com/api/music/partner/extra/wait/evaluate/work/list",
    "report_listen": "https://interface.music.163.com/weapi/partner/resource/interact/report",
}

MAX_TOTAL_PER_DAY = 20  # 平台硬上限（基础5 + 额外15）；实际每日目标由 pacing.daily_quota() 决定


def _post_interact(session, logger, work: dict, interact_type: str) -> bool:
    """上报一次互动事件（PLAY_START / PLAY_END）。失败只告警，不阻断评分。"""
    csrf = session.cookies.get("__csrf", "")
    data = {
        "workId": work["id"],
        "resourceId": work.get("resourceId", ""),
        "bizResourceId": "",
        "interactType": interact_type,
        "csrf_token": csrf,
    }
    params = weapi_encrypt(data)
    try:
        resp = session.post(
            url=f"{API['report_listen']}?csrf_token={csrf}",
            data=params,
            headers={"Referer": "https://mp.music.163.com/"},
            timeout=20,
        ).json()
    except Exception as e:
        logger.warning(f"听歌上报（{interact_type}）异常: {e}")
        return False
    if resp.get("code") != 200:
        logger.warning(
            f"听歌上报（{interact_type}）异常: {resp.get('message', resp.get('msg', ''))}"
        )
        return False
    logger.debug(f"听歌上报（{interact_type}）成功")
    return True


def report_listen(session, logger, work: dict, pacing=None) -> None:
    """上报一次完整播放：PLAY_START → 真实等待（≈歌曲时长）→ PLAY_END。

    2026-12-03 审查：原先只在额外任务里发一次瞬时 PLAY_END，服务端看到的是
    「0 秒播完」；基础任务干脆不报。这里改成有头有尾、且 END 与评分之间隔了
    真实时长。pacing 关闭时退化为旧的单发 PLAY_END（保持兼容）。
    """
    if pacing is None or not pacing.enabled:
        _post_interact(session, logger, work, "PLAY_END")
        return
    started = _post_interact(session, logger, work, "PLAY_START")
    secs = pacing.play_seconds(work)
    logger.debug(f"播放等待 {secs:.0f}s")
    time.sleep(secs)
    if started:
        _post_interact(session, logger, work, "PLAY_END")
    else:
        # PLAY_START 不被接受时仍补一次 PLAY_END，保证评分前置条件存在
        _post_interact(session, logger, work, "PLAY_END")
    # 曲终到点下评分之间的手速：真人不会 0 秒同步，但也不会隔几分钟
    time.sleep(random.uniform(0.8, 4.0))


def _pause_between_songs(config: dict, logger) -> None:
    """两首歌之间的停顿（本轮第一首不等待）。

    2026-12-04 修正等待位置：原实现把间隔插在 PLAY_END 与 evaluate 之间，
    服务端看到「放完 → 空等 1.5~9 分钟 → 评分 → 1 秒后开下一首」。真人是
    「听完 → 1~4 秒评分 → 隔一阵 → 听下一首」。间隔属于歌与歌之间，
    不属于歌与评分之间，所以挪到这里（sign() 已不再等待）。

    计数器放在 config（同一次 run 内基础任务与额外任务共用），保证跨
    两段任务时也只有一个连续节奏，而不是每段重新不计间隔。
    """
    if int(config.get("_songs_this_run", 0)) <= 0:
        return
    pacing = config.get("_pacing")
    if pacing is not None and pacing.enabled:
        delay = pacing.interval()
        logger.debug(f"两首之间等待 {delay:.1f}s（对数正态）")
    else:
        delay = random.uniform(
            float(config.get("wait_time_min", 15)),
            float(config.get("wait_time_max", 20)),
        )
        logger.debug(f"两首之间等待 {delay:.1f}s（固定窗口）")
    time.sleep(delay)


def _mark_song_done(config: dict) -> None:
    """记一首"已经过去"（成功或失败都算，间隔不因失败消失）。"""
    config["_songs_this_run"] = int(config.get("_songs_this_run", 0)) + 1



def build_extra_score(work: dict, scorer) -> str:
    """按 supportExtraEvaTypes 构建 extraScore JSON 字符串

    必须用 json.dumps：builtin str(dict) 会产出单引号（{'2': 4}），
    不是合法 JSON，真实客户端不会这么发（实现指纹会泄漏）。
    """
    dims = work.get("supportExtraEvaTypes") or []
    if not dims:
        return "{}"
    payload = {str(d): scorer() for d in dims}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class DailyTask:
    """每日 5 首基础评分"""

    def __init__(self, session, logger, config: dict):
        self.session = session
        self.logger = logger
        self.config = config

    def get_tasks(self) -> Tuple[bool, dict]:
        resp = self.session.get(url=API["daily_task"], timeout=20).json()
        data = resp.get("data", {})
        count = data.get("count", 0)
        completed = data.get("completedCount", 0)
        self.logger.info(f"今日基础任务: [{completed}/{count}]")
        return (count == completed), data

    def run(self, pick_score, tags_cb, comment_cb) -> dict:
        complete, task_data = self.get_tasks()
        result = {"type": "daily", "done": 0, "failed": 0, "id": str(task_data.get("id", ""))}
        if complete or not task_data.get("works"):
            self.logger.info("基础任务已全部完成（或今日已达标）")
            return result

        signer = Signer(
            self.session,
            result["id"],
            self.logger,
            {
                **self.config,
                "_pick_score_cb": lambda: pick_score(),
                "_tags_cb": tags_cb,
                "_comment_cb": comment_cb,
            },
            debug=self.config.get("_debug", False),
        )
        # 今日总目标（基础 + 额外）；基础任务最多做其中 min(可用, 目标) 首
        quota = int(self.config.get("_daily_quota") or MAX_TOTAL_PER_DAY)
        target_count = min(len(task_data.get("works", [])), quota)
        for task in task_data.get("works", []):
            work = task.get("work", {})
            if task.get("completed"):
                self.logger.info(f"「{work_ref(work)[0]}」已有评分：{task.get('score')}分")
                continue
            # 每日目标由 pacing.daily_quota() 决定（humanize 关闭时退回每日上限）
            if result["done"] + result["failed"] >= target_count:
                self.logger.info(f"今日目标 {target_count} 首已达成，停止基础任务")
                break
            try:
                # 两首之间的停顿在这里，不在评分前（见 _pause_between_songs）
                _pause_between_songs(self.config, self.logger)
                # 先听（PLAY_START → 时长 → PLAY_END），再评分（曲终 1~4 秒内）
                report_listen(
                    self.session, self.logger, work, self.config.get("_pacing")
                )
                ok, _ = signer.sign(work, extra_score=build_extra_score(work, pick_score))
                if ok:
                    result["done"] += 1
                else:
                    result["failed"] += 1
            except Exception as e:
                # 单首异常不炸穿整轮（对齐 ExtraTask 的容错粒度）
                self.logger.warning(f"处理「{work_ref(work)[0]}」失败: {e}")
                result["failed"] += 1
            finally:
                _mark_song_done(self.config)
            # 全程只有 _pause_between_songs 一处间隔睡眠，sign() 内不再等待
        return result


class ExtraTask:
    """额外评分任务（v3：完整 new-protocol payload）"""

    def __init__(self, session, logger, config: dict):
        self.session = session
        self.logger = logger
        self.config = config

    def get_extra_tasks(self) -> Tuple[List[dict], int]:
        resp = self.session.get(
            url=API["extra_list"], headers={"Referer": "https://mp.music.163.com/"}, timeout=20
        ).json()
        if resp.get("code") != 200:
            raise RuntimeError(f"获取额外任务失败: {resp.get('message', '未知错误')}")
        tasks = resp.get("data", [])
        uncompleted = [t for t in tasks if not t.get("completed")]
        completed_count = len([t for t in tasks if t.get("completed")])
        return uncompleted, completed_count

    def run(self, pick_score, tags_cb, comment_cb, task_id: str = "", remaining_quota: int = None) -> dict:
        result = {"type": "extra", "done": 0, "failed": 0}

        uncompleted, completed_count = self.get_extra_tasks()
        limit = int(self.config.get("extra_task_limit", 0) or 0)
        if limit <= 0:
            # 新协议每日最多 dailyMaxExtendEvaluateScore（15）
            limit = min(len(uncompleted) + completed_count, 15)
        # 今日剩余目标（pacing 配额 - 基础任务已完成）优先，避免「每天固定 20 首」
        if remaining_quota is not None:
            limit = min(limit, max(0, remaining_quota))
        remaining = max(0, limit - completed_count)
        if remaining <= 0:
            self.logger.info(f"额外任务已完成 {completed_count}，达到上限 {limit}")
            return result

        self.logger.info(
            f"待完成额外评分: {len(uncompleted)} 个（本轮上限 {limit}，已完成 {completed_count}）"
        )

        signer = Signer(
            self.session,
            task_id,  # 新协议：统一使用每日任务的 task_id
            self.logger,
            {
                **self.config,
                "_pick_score_cb": lambda: pick_score(),
                "_tags_cb": tags_cb,
                "_comment_cb": comment_cb,
            },
            debug=self.config.get("_debug", False),
        )

        done_in_this_run = 0
        for task in uncompleted:
            if done_in_this_run >= remaining:
                break
            work = task.get("work", {})
            try:
                # 与基础任务共用同一个"已过几首"计数器，跨段也是连续节奏
                _pause_between_songs(self.config, self.logger)
                report_listen(
                    self.session, self.logger, work, self.config.get("_pacing")
                )
                ok, _ = signer.sign(
                    work,
                    is_extra=True,
                    extra_score=build_extra_score(work, pick_score),
                )
                if ok:
                    result["done"] += 1
                    done_in_this_run += 1
                else:
                    result["failed"] += 1
            except Exception as e:
                self.logger.warning(f"处理「{work_ref(work)[0]}」失败: {e}")
                result["failed"] += 1
                continue
            finally:
                _mark_song_done(self.config)
        self.logger.info(f"额外评分任务完成: 本次 {result['done']} 个")
        return result
