"""节奏顺序测试：锁定「听完 → 秒级评分 → 隔一阵 → 下一首」的事件序列。

背景（2026-12-04）：humanize 第一版把间隔 sleep 放在 sign() 里（PLAY_END 之后、
evaluate 之前），服务端看到的是「歌放完 1.5~9 分钟才打分，打完 1 秒开下一首」。
这些断言就是防止那种顺序回归：检测器看日志时间戳看不出差别（间隔总和一样），
只有事件相邻关系能区分。

测的是 shape，不是数值：不关心 sleep 具体多少秒，只关心它落在哪两个事件之间。
"""
import re

import pytest

from src import tasks as tasks_mod
from src.pacing import Pacing
from src.tasks import DailyTask


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    """按 URL 记账的假会话：只关心"发生了什么"，以及发生的先后顺序。"""

    def __init__(self, works, events):
        self.works = works
        self.events = events
        self.cookies = {"MUSIC_U": "u", "__csrf": "csrf"}
        self.headers = {}

    def get(self, url, **kwargs):
        self.events.append(("request", "daily_task"))
        return _Resp(
            {
                "data": {
                    "count": len(self.works),
                    "completedCount": 0,
                    "id": 12345,
                    "works": [{"work": w} for w in self.works],
                }
            }
        )

    def post(self, url, **kwargs):
        if "interact/report" in url:
            self.events.append(("request", "play"))
            return _Resp({"code": 200})
        if "work/evaluate" in url:
            self.events.append(("request", "score"))
            return _Resp({"code": 200})
        self.events.append(("request", "other"))
        return _Resp({"code": 200})


class _DummyLogger:
    def debug(self, *a, **k):
        pass

    info = warning = error = debug


def _run_two_songs(monkeypatch, interval_median=150.0):
    events = []
    works = [{"id": 1001, "name": "a"}, {"id": 1002, "name": "b"}]  # 无 duration → U(60,150)

    def fake_sleep(secs):
        events.append(("sleep", float(secs)))

    monkeypatch.setattr(tasks_mod.time, "sleep", fake_sleep)

    pacing = Pacing(
        {
            "interval_median": interval_median,
            "interval_sigma": 0.75,
            "long_pause_prob": 0.0,
            "daily_min": 2,
            "daily_max": 2,
            "play_seconds_min": 60,
            "play_seconds_max": 150,
        }
    )
    config = {
        "_pacing": pacing,
        "_daily_quota": 2,
        "_songs_this_run": 0,
        "wait_time_min": 15,
        "wait_time_max": 20,
    }
    session = _FakeSession(works, events)
    task = DailyTask(session, _DummyLogger(), config)
    result = task.run(lambda: 3, lambda s: f"{s}-A-1", lambda: "")

    # 顺序校验用的骨架：只保留 request/play/score/sleep 的相对位置
    skeleton = [kind for kind, _ in events]
    # 第一个请求是取任务（GET），之后才是播放/评分
    return events, result, skeleton


def test_interval_belongs_between_songs_not_before_score(monkeypatch):
    """两次播放之间必须有一次 ≥20s 的停顿；PLAY_END→评分之间不允许出现这种停顿。"""
    events, result, _ = _run_two_songs(monkeypatch)
    assert result["done"] == 2

    # 事件序列：request(play) sleep(播放) request(play) sleep(点击) request(score)
    #          sleep(间隔) request(play) sleep(播放) request(play) sleep(点击) request(score)
    play_idx = [i for i, (k, v) in enumerate(events) if k == "request" and v == "play"]
    score_idx = [i for i, (k, v) in enumerate(events) if k == "request" and v == "score"]
    assert len(play_idx) == 4 and len(score_idx) == 2, events

    # 第一首：第二个 play（PLAY_END）到第一个 score 之间只有"点击延迟"这种小 sleep
    between_end_and_score = [s for k, s in events[play_idx[1] + 1 : score_idx[0]] if k == "sleep"]
    assert between_end_and_score, "曲终到评分之间应有 1~4 秒的手速延迟"
    assert all(0.5 <= s <= 5.0 for s in between_end_and_score), (
        f"评分前的等待={between_end_and_score}，不应出现长间隔（间隔属于两首歌之间）"
    )

    # 第一首 score 到第二首首个 play（PLAY_START）之间：恰好一次长间隔
    between_score_and_next_play = [
        s for k, s in events[score_idx[0] + 1 : play_idx[2]] if k == "sleep"
    ]
    assert len(between_score_and_next_play) == 1, events
    assert between_score_and_next_play[0] >= 20.0, (
        f"两首之间的间隔只有 {between_score_and_next_play[0]:.1f}s，太短"
    )


def test_first_song_has_no_leading_pause(monkeypatch):
    """本轮第一首之前不产生既有间隔（开场不该先干坐几分钟）。"""
    events, _, _ = _run_two_songs(monkeypatch)
    first_play = next(i for i, (k, v) in enumerate(events) if k == "request" and v == "play")
    leading_sleeps = [s for k, s in events[:first_play] if k == "sleep"]
    assert leading_sleeps == [], f"第一首之前出现了等待 {leading_sleeps}"


def test_sign_itself_does_not_sleep(monkeypatch):
    """sign() 必须保持零等待：否则会与 _pause_between_songs 叠加成双段等待。"""
    from src.signer import Signer

    sleeps = []
    monkeypatch.setattr("src.signer.time.sleep", lambda s: sleeps.append(s))

    class _S(_FakeSession):
        def post(self, url, **kwargs):
            return _Resp({"code": 200})

    signer = Signer(_S([], []), "123", _DummyLogger(), {}, debug=False)
    ok, _ = signer.sign({"id": 1, "duration": 200000}, extra_score="{}")
    assert ok is True
    assert sleeps == [], f"sign() 内部不应 sleep，实际 {sleeps}"


def test_pause_uses_counter_across_task_segments():
    """基础任务与额外任务共用计数：跨段仍只有一处节奏。"""
    from src.tasks import _mark_song_done, _pause_between_songs

    calls = []
    logger = _DummyLogger()
    pacing = Pacing({"interval_median": 150, "interval_sigma": 0.75})
    config = {"_pacing": pacing, "_songs_this_run": 0}

    # 计数器为 0 → 不等待；不真正 sleep（只看分支是否走到）
    import src.tasks as t

    orig = t.time.sleep
    t.time.sleep = lambda s: calls.append(s)
    try:
        _pause_between_songs(config, logger)
        assert calls == []
        _mark_song_done(config)
        _pause_between_songs(config, logger)
        assert len(calls) == 1 and calls[0] >= 20
        _mark_song_done(config)
        _pause_between_songs(config, logger)
        assert len(calls) == 2
    finally:
        t.time.sleep = orig
