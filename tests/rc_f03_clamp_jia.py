"""resincast-03 / rc_f03 · 口径甲：合模到位信号与浇注重量并入同一数据库事务。

现场锚点
--------
模具 ``MOLD-A-01``（双叶面叶轮）分型面还留着一道能伸进一张纸的缝，
合模销（导柱）露出半截、传感器报未到位；地磅屏幕却已先跳出克数，
动作写口若只信工单上陈旧的 ``clamp_ok`` 标记，就会把克数写进正式重量行。

本文件锁定**口径甲**（全链路唯一正确性口径，不与影子克数口径混用）：

* 销未到底 / 传感器未到位时，称重写口在同一个立即事务内重读合模信号；
* 门禁不过则整包退回：``casting_jobs.pour_weight_g`` 正式重量行零改，
  不写正式重量台账、不写“称重”时间线、不扣料桶、不预约固化房；
* 合模复位口诀（须知/口播）只是提醒，任何勾选或文案都不能把
  “销未到底”写成“已到位”。

这些用例在修复前的旧代码上必须是红的。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import actions_svc, main as main_mod
from backend.casting import jobs as job_svc
from backend.config import JOB_STATUS_DRAFT, JOB_STATUS_POURING, JOB_STATUS_CURING
from backend.db import connect, init_schema, load_seed
from backend.inventory import pails as pail_svc
from backend.rules import RuleError

CASE_ID = "resincast-03"
MOLD_CODE = "MOLD-A-01"
IMPELLER_NAME = "双叶面叶轮"
PAIL_CODE = "PAIL-A01"
SEAM_GRAMS = 1280.0


@pytest.fixture()
def seam_env(tmp_path):
    """全新临时种子库，并复现 MOLD-A-01 合模传感器未到位的缝。"""
    db_path = tmp_path / "rc_f03_clamp_jia.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)

    mold = conn.execute(
        "SELECT * FROM molds WHERE mold_code = ?", (MOLD_CODE,)
    ).fetchone()
    pail = conn.execute(
        "SELECT * FROM resin_pails WHERE pail_code = ?", (PAIL_CODE,)
    ).fetchone()
    job = conn.execute("SELECT * FROM casting_jobs WHERE id = 1").fetchone()

    assert mold is not None and mold["cavity_name"] == IMPELLER_NAME
    assert job is not None and int(job["mold_id"]) == int(mold["id"])
    assert job["status"] == "在浇注"
    assert int(job["clamp_ok"]) == 1  # 工单上的合模标记是早先合模时写下的

    pail_before = float(pail["remain_kg"])

    # 复现题面：合模销悬在半空、分型面留缝 —— 物理传感器翻成未到位。
    conn.execute("UPDATE molds SET clamp_sensor_ok = 0 WHERE id = ?", (mold["id"],))
    conn.commit()

    yield SimpleNamespace(
        case_id=CASE_ID,
        path=db_path,
        conn=conn,
        mold_id=int(mold["id"]),
        pail_id=int(pail["id"]),
        job_id=int(job["id"]),
        pail_before=pail_before,
    )
    conn.close()


def _formal_weight_g(conn, job_id: int) -> float:
    return float(
        conn.execute(
            "SELECT COALESCE(pour_weight_g, 0) FROM casting_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()[0]
    )


def _formal_ledger_rows(conn, job_id: int) -> int | None:
    exists = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'pour_weight_entries'"
    ).fetchone()[0]
    if not exists:
        return None  # 正式重量台账表尚未落地
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM pour_weight_entries WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
    )


def test_jia_seam_write_is_rolled_back_and_formal_row_unchanged(seam_env):
    """失败测甲：销未到底时，动作写口不得把克数写进正式重量行。"""
    env = seam_env

    with pytest.raises(RuleError, match="合模"):
        actions_svc.record_pour_weight(
            env.conn,
            job_id=env.job_id,
            pour_weight_g=SEAM_GRAMS,
            return_weight_g=120.0,
            operator="cast01",
        )

    # 甲口径：整包退回，正式重量行零改。
    assert _formal_weight_g(env.conn, env.job_id) == 0.0
    return_g = float(
        env.conn.execute(
            "SELECT COALESCE(return_weight_g, 0) FROM casting_jobs WHERE id = ?",
            (env.job_id,),
        ).fetchone()[0]
    )
    assert return_g == 0.0
    assert env.conn.execute(
        "SELECT COUNT(*) FROM job_timeline WHERE job_id = ? AND phase = '称重'",
        (env.job_id,),
    ).fetchone()[0] == 0
    assert env.conn.execute(
        "SELECT COUNT(*) FROM pour_events",
    ).fetchone()[0] == 0
    ledger = _formal_ledger_rows(env.conn, env.job_id)
    assert ledger == 0  # 被拒克数不得在正式重量台账留半行


def test_jia_http_weight_port_returns_400_without_booking(seam_env, monkeypatch):
    """动作写口 HTTP 面：/api/actions/pour-weight 必须 400 且三页数据不动。"""
    env = seam_env
    monkeypatch.setattr(main_mod, "_conn", env.conn)

    with TestClient(main_mod.app) as client:
        login = client.post(
            "/api/login", json={"username": "cast01", "password": "cast01"}
        )
        assert login.status_code == 200, login.text
        headers = {"X-Token": login.json()["token"]}

        resp = client.post(
            "/api/actions/pour-weight",
            headers=headers,
            json={
                "job_id": env.job_id,
                "pour_weight_g": SEAM_GRAMS,
                "return_weight_g": 120,
            },
        )
        assert resp.status_code == 400, resp.text
        assert "合模" in resp.json()["error"]

        detail = client.get(f"/api/jobs/{env.job_id}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["job"]["pour_weight_g"] == 0

        pails = client.get("/api/inventory/pails", headers=headers).json()["items"]
        pail = next(p for p in pails if p["id"] == env.pail_id)
        assert float(pail["remain_kg"]) == env.pail_before

        metrics = client.get("/api/metrics/summary", headers=headers).json()
        # 种子库在浇注只有工单 1；被拒克数不得让“在浇注”瓦片加一。
        assert metrics["tiles"]["在浇注"] == 1


def test_jia_self_declared_clamp_checkbox_cannot_override_dead_sensor(seam_env):
    """工单页勾选“合模到位”不能把传感器未到位写成已到位，且新工单不得进入浇注。"""
    env = seam_env
    job = job_svc.create_draft_job(
        env.conn,
        job_code="RC-F03-JIA-NEW",
        mold_id=env.mold_id,
        recipe_id=1,
        pail_id=env.pail_id,
        is_trial=False,
        operator="cast01",
        note=CASE_ID,
    )
    actions_svc.claim_mold(
        env.conn,
        mold_id=env.mold_id,
        job_id=job["id"],
        lane="A",
        operator="cast01",
    )

    with pytest.raises(RuleError, match="合模"):
        actions_svc.start_pour(
            env.conn,
            job_id=job["id"],
            vacuum_kpa=92.0,
            clamp_ok=True,  # 工单页复选框即使勾上
            operator="cast01",
        )

    again = job_svc.get_job(env.conn, job["id"])
    assert again["status"] == JOB_STATUS_DRAFT
    assert int(again["clamp_ok"]) == 0


def test_jia_handbook_reset_mnemonic_is_only_a_reminder():
    """须知里的合模复位口诀只能提醒，不能充当到位信号。"""
    from backend import ops_manual, ref_catalog

    ops_blob = "\n".join(ops_manual.PARAGRAPHS)
    assert "合模传感器复位" in ops_blob  # 口诀保留

    sections = ref_catalog.handbook_sections()
    book_blob = "\n".join(f"{s['title']} {s['body']}" for s in sections)
    assert "MOLD-A-01" in book_blob
    assert "一张纸" in book_blob  # 缝的判定口径
    assert "口诀" in book_blob and "提醒" in book_blob
    assert ("禁止记" in book_blob or "不得记" in book_blob)
    assert "整笔退回" in book_blob or "整笔消失" in book_blob


def test_jia_healthy_clamp_records_exactly_one_formal_weight(tmp_path):
    """正向护栏：传感器正常时首笔正式重量入账并扣桶；重复正式入账被事务拒绝。"""
    db_path = tmp_path / "rc_f03_jia_ok.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)
    try:
        job = actions_svc.record_pour_weight(
            conn,
            job_id=1,
            pour_weight_g=1280.0,
            return_weight_g=120.0,
            operator="cast01",
        )
        assert float(job["pour_weight_g"]) == 1280.0
        pail = pail_svc.get_pail(conn, 1)
        assert abs(float(pail["remain_kg"]) - 131.22) < 1e-6
        assert _formal_ledger_rows(conn, 1) == 1

        # 同一工单第二笔“正式重量”不得双双入账：第二笔整包退回，正式行仍是首笔。
        with pytest.raises(RuleError):
            actions_svc.record_pour_weight(
                conn,
                job_id=1,
                pour_weight_g=1300.0,
                return_weight_g=None,
                operator="cast01",
            )
        assert _formal_weight_g(conn, 1) == 1280.0
        assert _formal_ledger_rows(conn, 1) == 1
        pail = pail_svc.get_pail(conn, 1)
        assert abs(float(pail["remain_kg"]) - 131.22) < 1e-6
    finally:
        conn.close()


def _healthy_weighed_job1(tmp_path, code: str = "rc_f03_cure.db"):
    """造一个合模正常、已正式称重的工单 1（返回连接，调用方负责关闭）。"""
    db_path = tmp_path / code
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)
    actions_svc.record_pour_weight(
        conn, job_id=1, pour_weight_g=1280.0, return_weight_g=120.0, operator="cast01"
    )
    return conn


def test_jia_seam_reappearing_after_weight_blocks_cure_room(tmp_path):
    """称重后缝才出现（传感器翻 0）：这套带缝叶轮不得推进固化房。"""
    conn = _healthy_weighed_job1(tmp_path)
    try:
        conn.execute("UPDATE molds SET clamp_sensor_ok = 0 WHERE mold_code = 'MOLD-A-01'")
        conn.commit()

        with pytest.raises(RuleError, match="合模"):
            actions_svc.enter_curing(conn, job_id=1, bay_id=2, operator="cast01")

        job = job_svc.get_job(conn, 1)
        assert job["status"] == JOB_STATUS_POURING  # 没有被推进固化中
        assert job["bay_id"] is None
        bay = conn.execute("SELECT status, current_job_id FROM cure_bays WHERE id = 2").fetchone()
        assert bay["status"] == "空闲" and bay["current_job_id"] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM job_timeline WHERE job_id = 1 AND phase = '固化'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_jia_enter_cure_bay_failure_rolls_back_status_and_reservation(tmp_path):
    """房位分配失败时工单状态必须同事务回滚：指标台与固化页不得各说各话。"""
    conn = _healthy_weighed_job1(tmp_path, code="rc_f03_cure_split.db")
    try:
        # BAY-N1(id=1) 已被种子工单 3 占用 -> 房位分配必失败。
        with pytest.raises(RuleError, match="房位已被占用"):
            actions_svc.enter_curing(conn, job_id=1, bay_id=1, operator="cast01")

        job = job_svc.get_job(conn, 1)
        assert job["status"] == JOB_STATUS_POURING  # 旧实现会先提交成“固化中”
        assert job["bay_id"] is None
        bay1 = conn.execute("SELECT status, current_job_id FROM cure_bays WHERE id = 1").fetchone()
        assert bay1["status"] == "固化中" and int(bay1["current_job_id"]) == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM pour_events WHERE job_id = 1 AND event_type = '固化入房'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM job_timeline WHERE job_id = 1 AND phase = '固化'"
        ).fetchone()[0] == 0

        # 换到空闲且探头正常的 BAY-N2(id=2)：状态推进与房位预约同一次成功。
        result = actions_svc.enter_curing(conn, job_id=1, bay_id=2, operator="cast01")
        assert result["status"] == JOB_STATUS_CURING and int(result["bay_id"]) == 2
        bay2 = conn.execute("SELECT status, current_job_id FROM cure_bays WHERE id = 2").fetchone()
        assert bay2["status"] == "固化中" and int(bay2["current_job_id"]) == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM pour_events WHERE job_id = 1 AND event_type = '固化入房'"
        ).fetchone()[0] == 1
        buckets = job_svc.metrics_buckets(conn)
        assert buckets["curing"] == 2  # 种子工单 3 + 工单 1，与固化页占用房位数一致
        busy = conn.execute("SELECT COUNT(*) FROM cure_bays WHERE status != '空闲'").fetchone()[0]
        assert busy == 2
    finally:
        conn.close()


def test_jia_enter_cure_without_formal_weight_rejected(tmp_path):
    """没有正式克数的工单不得进固化（克数条整笔消失时也没有房位预约）。"""
    db_path = tmp_path / "rc_f03_cure_noweight.db"
    conn = connect(db_path)
    init_schema(conn)
    load_seed(conn)  # 工单 1 的 pour_weight_g 仍为 0
    try:
        with pytest.raises(RuleError, match="缺少浇注重量"):
            actions_svc.enter_curing(conn, job_id=1, bay_id=2, operator="cast01")
        job = job_svc.get_job(conn, 1)
        assert job["status"] == JOB_STATUS_POURING and job["bay_id"] is None
    finally:
        conn.close()


def test_jia_five_pages_hold_the_seam_line(seam_env, monkeypatch):
    """五页验收：缝还在时工单/料桶/指标台/固化/须知五处口径一致，前端产物带缝态。"""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(main_mod, "_conn", seam_env.conn)

    with TestClient(main_mod.app) as client:
        login = client.post(
            "/api/login", json={"username": "cast01", "password": "cast01"}
        )
        headers = {"X-Token": login.json()["token"]}

        # 工单页数据源：MOLD-A-01 双叶面叶轮传感器未到位、正式重量空白。
        jobs = client.get("/api/jobs", headers=headers).json()["items"]
        job1 = next(j for j in jobs if j["id"] == seam_env.job_id)
        assert job1["mold_code"] == "MOLD-A-01"
        assert job1["cavity_name"] == "双叶面叶轮"
        assert int(job1["clamp_sensor_ok"]) == 0
        assert float(job1["pour_weight_g"]) == 0.0

        # 料桶页：余量原封不动。
        pails = client.get("/api/inventory/pails", headers=headers).json()["items"]
        pail = next(p for p in pails if p["id"] == seam_env.pail_id)
        assert float(pail["remain_kg"]) == seam_env.pail_before == 132.5

        # 指标台：在浇注数不得加一（种子基线 1）。
        metrics = client.get("/api/metrics/summary", headers=headers).json()
        assert metrics["tiles"]["在浇注"] == 1

        # 固化页：没有为工单 1 新增房位预约（与指标台各说各话的反面）。
        bays = client.get("/api/cure/bays", headers=headers).json()["items"]
        assert all(b.get("current_job_id") != seam_env.job_id for b in bays)
        assert all(b.get("job_code") != "RC-251201-01" for b in bays)

        # 须知页：F03 纪律条款在，且复位口诀仅作提醒保留。
        handbook = client.get("/api/handbook", headers=headers).json()["sections"]
        f03 = next(s for s in handbook if s["id"] == "rc-f03-clamp-discipline")
        assert "一张纸" in f03["body"] and "整笔退回" in f03["body"]
        assert any("合模传感器复位" in s["body"] for s in handbook)

    # 前端五页产物必须包含对应的缝态呈现与动作接线（不是只改后端判断）。
    jobs_view = (repo_root / "frontend/js/views/jobs_desk.js").read_text(encoding="utf-8")
    assert "clamp_sensor_ok" in jobs_view and "record-weight" in jobs_view
    assert "未到位·有缝" in jobs_view
    cure_view = (repo_root / "frontend/js/views/cure_desk.js").read_text(encoding="utf-8")
    assert "预约工单" in cure_view and "同一数据库事务" in cure_view
    inv_view = (repo_root / "frontend/js/views/inventory_desk.js").read_text(encoding="utf-8")
    assert "合模到位后的正式称重" in inv_view
    app_js = (repo_root / "frontend/js/app.js").read_text(encoding="utf-8")
    assert "submitWeight" in app_js and "modal==='weight'" in app_js
