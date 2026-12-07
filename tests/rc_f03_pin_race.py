"""resincast-03 / rc_f03 · 争用失败测：两台地磅同时对打未合严称重。

复现的争用事故
--------------
MOLD-A-01 合模传感器未到位（分型面有缝），两台地磅几乎同时把各自读到的
克数 POST 到称重写口。旧实现没有立即写锁、事务也不重读合模信号，
只凭工单上陈旧的 ``clamp_ok=1`` 放行，于是两笔都被写成“有重量”：

* 正式重量行被后写覆盖 / 两笔时间线都落库；
* 料桶被按克数扣减（或并发下发生丢更新 / database is locked）；
* 没有任何锁把“合模信号 + 重量 + 扣桶”串行成一笔。

口径甲的修复要求
----------------
称重写口以 ``BEGIN IMMEDIATE`` 取得写锁，在同一事务内重读合模传感器与
工单合模标记；缝还在时两笔都走门禁失败并整包回退。断言：

1. 两台地磅的请求**没有一笔成功入账**，且拿到的都是合模门禁错误
   （不允许把锁异常当成正常结果）；
2. 正式重量行仍为 0、正式重量台账 0 行、称重时间线 0 条、
   料桶余量原封不动、扣减流水 0 条；
3. 正向争用（合模正常、同一工单两笔并发）下，立即锁 + 工单唯一正式
   台账保证恰好一笔正式入账，料桶只扣该笔克数。

配套的对打脚本见 ``scripts/race_rc_f03_clamp_duel.py``（打真实 HTTP 栈）。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from backend import actions_svc
from backend.db import connect, init_schema, load_seed
from backend.rules import RuleError

MOLD_CODE = "MOLD-A-01"
PAIL_ID = 1
JOB_ID = 1
PAIL_BEFORE_KG = 132.5


@pytest.fixture()
def seam_race_env(tmp_path):
    db_path = tmp_path / "rc_f03_pin_race.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)

    mold = conn.execute(
        "SELECT id FROM molds WHERE mold_code = ?", (MOLD_CODE,)
    ).fetchone()
    assert mold is not None
    # 缝：传感器未到位；种子工单 1 仍是在浇注 + clamp_ok=1 的陈旧标记。
    conn.execute("UPDATE molds SET clamp_sensor_ok = 0 WHERE id = ?", (mold["id"],))
    conn.commit()

    yield SimpleNamespace(path=db_path, conn=conn)
    conn.close()


def _table_exists(conn, name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()[0]
    )


def _run_duel(db_path, *, seam: bool, grams=(1280.0, 1360.0)) -> list[dict]:
    """两台地磅各持独立连接、用屏障同时发起称重写口。"""
    barrier = threading.Barrier(2)
    outcomes: list[dict] = []
    outcome_lock = threading.Lock()

    def scale_writer(scale: int, grams_g: float) -> None:
        writer_conn = connect(db_path)
        try:
            barrier.wait(timeout=15)
            try:
                job = actions_svc.record_pour_weight(
                    writer_conn,
                    job_id=JOB_ID,
                    pour_weight_g=grams_g,
                    return_weight_g=None,
                    operator=f"scale-duel-{scale}",
                )
                outcome = {"scale": scale, "ok": True, "weight_g": float(job["pour_weight_g"])}
            except RuleError as exc:
                outcome = {"scale": scale, "ok": False, "kind": "rule", "message": str(exc)}
            except Exception as exc:  # noqa: BLE001 - 争用下的锁/连接异常也要显式暴露
                outcome = {
                    "scale": scale,
                    "ok": False,
                    "kind": type(exc).__name__,
                    "message": repr(exc),
                }
            with outcome_lock:
                outcomes.append(outcome)
        finally:
            writer_conn.close()

    threads = [
        threading.Thread(target=scale_writer, args=(1, grams[0]), name="scale-A"),
        threading.Thread(target=scale_writer, args=(2, grams[1]), name="scale-B"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "地磅并发线程超时未结束"
    return outcomes


def test_race_two_scales_on_unclamped_mold_both_rejected_no_double_book(seam_race_env):
    """争用失败测：未合严的模不得被两台地磅双双写成有重量。"""
    env = seam_race_env
    outcomes = _run_duel(env.path, seam=True)

    assert len(outcomes) == 2, outcomes
    booked = [o for o in outcomes if o["ok"]]
    assert booked == [], f"未合模争用中仍有克数入账：{outcomes}"

    for o in outcomes:
        assert o["kind"] == "rule", f"应返回合模门禁 RuleError，实际：{o}"
        assert "合模" in o["message"], f"错误信息必须指向合模门禁：{o}"

    # 正式重量行零改。
    weight = float(
        env.conn.execute(
            "SELECT COALESCE(pour_weight_g, 0) FROM casting_jobs WHERE id = ?",
            (JOB_ID,),
        ).fetchone()[0]
    )
    assert weight == 0.0

    # 正式重量台账无行（表不存在说明台账机制尚未落地，也算红向缺口）。
    if _table_exists(env.conn, "pour_weight_entries"):
        ledger_n = env.conn.execute(
            "SELECT COUNT(*) FROM pour_weight_entries WHERE job_id = ?", (JOB_ID,)
        ).fetchone()[0]
        assert int(ledger_n) == 0

    # 料桶余量原封不动，扣减流水与称重时间线均为 0。
    remain = float(
        env.conn.execute(
            "SELECT remain_kg FROM resin_pails WHERE id = ?", (PAIL_ID,)
        ).fetchone()[0]
    )
    assert remain == PAIL_BEFORE_KG
    assert env.conn.execute("SELECT COUNT(*) FROM pour_events").fetchone()[0] == 0
    assert env.conn.execute(
        "SELECT COUNT(*) FROM job_timeline WHERE job_id = ? AND phase = '称重'",
        (JOB_ID,),
    ).fetchone()[0] == 0


def test_race_healthy_mold_serializes_to_single_formal_booking(tmp_path):
    """正向争用护栏：合模正常时双秤并发，立即锁 + 唯一台账保证只入一笔。"""
    db_path = tmp_path / "rc_f03_pin_race_ok.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)
    conn.commit()
    try:
        outcomes = _run_duel(db_path, seam=False)

        ok_outcomes = [o for o in outcomes if o["ok"]]
        rule_outcomes = [o for o in outcomes if not o["ok"] and o["kind"] == "rule"]
        other = [o for o in outcomes if not o["ok"] and o["kind"] != "rule"]
        assert other == [], f"并发下出现未处理异常：{outcomes}"
        assert len(ok_outcomes) == 1, outcomes
        assert len(rule_outcomes) == 1, outcomes

        assert _table_exists(conn, "pour_weight_entries")
        rows = conn.execute(
            "SELECT pour_weight_g, deducted_kg FROM pour_weight_entries WHERE job_id = ?",
            (JOB_ID,),
        ).fetchall()
        assert len(rows) == 1
        winner_g = float(rows[0]["pour_weight_g"])
        deducted_kg = float(rows[0]["deducted_kg"])
        assert abs(deducted_kg - winner_g / 1000.0) < 1e-9

        remain = float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id = ?", (PAIL_ID,)).fetchone()[0]
        )
        assert abs(remain - (PAIL_BEFORE_KG - winner_g / 1000.0)) < 1e-6
        assert conn.execute(
            "SELECT COUNT(*) FROM pour_events WHERE event_type = '料桶扣减'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM job_timeline WHERE job_id = ? AND phase = '称重'",
            (JOB_ID,),
        ).fetchone()[0] == 1
    finally:
        conn.close()
