"""resincast-03 / rc_f03 · 失败测乙视角：料桶库存服务不得按未合模克数扣树脂。

口径选择说明
------------
题面给了甲（同事务整包退回）与乙（影子重量条 + 到底后原子升正）两个口径，
本项目**二选一采用口径甲**，全链路不得混用影子升正。因此本文件盯的是
乙所描述的那条事故链——

    地磅先跳出的克数（早于合模销到底）
        -> 动作写口把克数当成正式重量
        -> 料桶库存服务按这笔克数扣减 PAIL-A01
        -> 账面余量比实桶轻

在口径甲下，这笔克数在动作写口事务里就被整包退回，料桶扣减服务自身
也要认“合模到位 + 正式重量”边界：未合模工单的扣减请求一律拒绝，
``resin_pails.remain_kg`` 原封不动，且不存在任何影子克数扣桶。

这些用例在修复前的旧代码上必须是红的。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import main as main_mod
from backend.db import connect, init_schema, load_seed
from backend.inventory import pails as pail_svc
from backend.rules import RuleError

MOLD_CODE = "MOLD-A-01"
PAIL_CODE = "PAIL-A01"
PAIL_INITIAL_REMAIN_KG = 132.5
PREMATURE_GRAMS = 860.0  # 地磅先跳、合模销尚未到底的克数


@pytest.fixture()
def seam_pail(tmp_path):
    db_path = tmp_path / "rc_f03_scale_yi.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)

    mold = conn.execute(
        "SELECT id FROM molds WHERE mold_code = ?", (MOLD_CODE,)
    ).fetchone()
    pail = conn.execute(
        "SELECT id, remain_kg FROM resin_pails WHERE pail_code = ?", (PAIL_CODE,)
    ).fetchone()
    job = conn.execute("SELECT id, clamp_ok, status FROM casting_jobs WHERE id = 1").fetchone()
    assert mold is not None and pail is not None and job is not None

    # 缝还在：传感器未到位；工单 1 仍是早先的“已到位”标记、状态在浇注。
    conn.execute("UPDATE molds SET clamp_sensor_ok = 0 WHERE id = ?", (mold["id"],))
    conn.commit()

    yield SimpleNamespace(
        path=db_path,
        conn=conn,
        mold_id=int(mold["id"]),
        pail_id=int(pail["id"]),
        job_id=int(job["id"]),
        before=float(pail["remain_kg"]),
    )
    conn.close()


def _deduction_events(conn) -> list[tuple]:
    return conn.execute(
        "SELECT job_id, detail FROM pour_events WHERE event_type = '料桶扣减' ORDER BY id"
    ).fetchall()


def test_yi_premature_grams_never_deduct_pail(seam_pail):
    """失败测乙：按影子/提前克数扣桶会让账面比实桶轻 —— 必须原封不动。"""
    env = seam_pail

    # 走真实主链路：称重写口 -> 料桶扣减。
    from backend import actions_svc

    with pytest.raises(RuleError, match="合模"):
        actions_svc.record_pour_weight(
            env.conn,
            job_id=env.job_id,
            pour_weight_g=PREMATURE_GRAMS,
            return_weight_g=None,
            operator="cast01",
        )

    pail = pail_svc.get_pail(env.conn, env.pail_id)
    assert float(pail["remain_kg"]) == env.before == PAIL_INITIAL_REMAIN_KG
    assert pail["status"] == "在库"

    events = _deduction_events(env.conn)
    assert events == []  # 没有任何“料桶扣减”流水

    # 整张流水表也不应留下被退回那笔的任何痕迹（甲口径整包消失）。
    assert env.conn.execute("SELECT COUNT(*) FROM pour_events").fetchone()[0] == 0


def test_yi_inventory_service_itself_refuses_unclamped_job_deduction(seam_pail):
    """料桶库存服务边界：直接对未合模工单发起扣减也必须被拒绝。"""
    env = seam_pail

    with pytest.raises(RuleError, match="合模"):
        pail_svc.deduct_remain(
            env.conn,
            env.pail_id,
            PREMATURE_GRAMS / 1000.0,
            "cast01",
            job_id=env.job_id,
        )

    pail = pail_svc.get_pail(env.conn, env.pail_id)
    assert float(pail["remain_kg"]) == PAIL_INITIAL_REMAIN_KG
    assert _deduction_events(env.conn) == []


def test_yi_api_inventory_page_shows_unchanged_remain_after_rejected_scale(
    seam_pail, monkeypatch
):
    """料桶页数据源 /api/inventory/pails：被拒称重后余量不得减少。"""
    env = seam_pail
    monkeypatch.setattr(main_mod, "_conn", env.conn)

    with TestClient(main_mod.app) as client:
        login = client.post(
            "/api/login", json={"username": "cast01", "password": "cast01"}
        )
        headers = {"X-Token": login.json()["token"]}

        resp = client.post(
            "/api/actions/pour-weight",
            headers=headers,
            json={"job_id": env.job_id, "pour_weight_g": PREMATURE_GRAMS},
        )
        assert resp.status_code == 400
        assert "合模" in resp.json()["error"]

        pails = client.get("/api/inventory/pails", headers=headers).json()["items"]
        pail = next(p for p in pails if p["id"] == env.pail_id)
        assert float(pail["remain_kg"]) == PAIL_INITIAL_REMAIN_KG


def test_yi_healthy_deduction_is_aligned_to_formal_job_and_exact_grams(tmp_path):
    """正向对齐：合模正常时扣减必须挂在正式工单上，扣量 == 正式克数/1000。"""
    db_path = tmp_path / "rc_f03_scale_yi_ok.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)
    try:
        from backend import actions_svc

        actions_svc.record_pour_weight(
            conn,
            job_id=1,
            pour_weight_g=1280.0,
            return_weight_g=120.0,
            operator="cast01",
        )

        pail = pail_svc.get_pail(conn, 1)
        assert abs(float(pail["remain_kg"]) - (PAIL_INITIAL_REMAIN_KG - 1.28)) < 1e-9

        events = _deduction_events(conn)
        assert len(events) == 1
        assert int(events[0]["job_id"]) == 1  # 同笔对齐：扣减流水挂回本工单
        assert "1.28" in events[0]["detail"]
    finally:
        conn.close()
