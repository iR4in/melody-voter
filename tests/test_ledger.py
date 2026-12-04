"""Ledger 达标线口径测试。

回归点（2026-12-03）：`Ledger.self.target` 曾恒为模块常量 320，
而自动停止读的是账号配置 `target_points`，两者可能不一致。
"""
from datetime import date

import pytest

from src import ledger as ledger_mod
from src.ledger import TARGET_POINTS, Ledger


@pytest.fixture
def tmp_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_mod, "LEDGER_DIR", str(tmp_path))
    return tmp_path


def test_default_target_is_module_constant(tmp_ledger):
    lg = Ledger(name="t")
    assert lg.target == TARGET_POINTS == 320


def test_custom_target_used_by_summary(tmp_ledger):
    lg = Ledger(name="t", target=400)
    s = lg.current_period_summary()
    assert s["target"] == 400
    assert s["remaining_points"] == 400  # 账本为空


def test_custom_target_used_by_report(tmp_ledger):
    lg = Ledger(name="t", target=400)
    lg.record(done=10, failed=0, note="test")
    text = lg.print_report(show_est=True)
    # 剩余 = 400 - 账本预估值；若仍按 320 会算出 297 附近
    s = lg.current_period_summary()
    assert f"~{s['remaining_points']} 分" in text
    assert s["remaining_points"] == 400 - s["est_points"]
    assert "320" not in text


def test_target_none_and_garbage_fall_back(tmp_ledger):
    assert Ledger(name="a", target=None).target == TARGET_POINTS
    assert Ledger(name="b", target="abc").target == TARGET_POINTS
    assert Ledger(name="c", target="500").target == 500


def test_record_and_today_done(tmp_ledger):
    lg = Ledger(name="t")
    lg.record(done=3, failed=1)
    lg.record(done=2, failed=0)
    assert lg.today_done() == 5
    assert len(lg._rows()) == 2


def test_remaining_counts_recorded_songs(tmp_ledger):
    lg = Ledger(name="t", target=100)
    lg.record(done=20, failed=0)
    s = lg.current_period_summary()
    assert s["est_points"] > 0
    assert s["remaining_points"] == max(0, 100 - s["est_points"])


def test_period_anchor_rolls_every_28_days(tmp_ledger):
    lg = Ledger(name="t")
    start, end = lg.period_bounds(date(2026, 11, 9))
    assert start == date(2026, 11, 9)
    assert (end - start).days == 27
    assert lg.period_number(date(2026, 11, 9)) == 74
    # 12-07 起进入 75 期
    assert lg.period_number(date(2026, 12, 7)) == 75
