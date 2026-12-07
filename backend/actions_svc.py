"""动作向 API：开浇注、占模具、状态推进。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.casting import jobs as job_svc
from backend.config import (
    JOB_STATUS_CURING,
    JOB_STATUS_DEMOLD,
    JOB_STATUS_DRAFT,
    JOB_STATUS_POURING,
    JOB_STATUS_SCRAP,
    JOB_STATUS_SHADOW,
)
from backend.cure import bays as bay_svc
from backend.db import immediate_write, utc_now
from backend.inventory import pails as pail_svc
from backend.rules import RuleError, require_non_empty, require_positive
from backend import validators as vld


def claim_mold(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    lane: str,
    operator: str,
) -> dict[str, Any]:
    lane_val = vld.lint_lane(require_non_empty(lane, "车道不能为空"))
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    job = job_svc.get_job(conn, job_id)
    if int(job["mold_id"]) != int(mold_id):
        raise RuleError("工单与模具不匹配")
    active = conn.execute(
        """
        SELECT * FROM mold_claims
        WHERE mold_id = ? AND active = 1 AND job_id <> ?
        """,
        (mold_id, job_id),
    ).fetchone()
    if active:
        raise RuleError("同模具双路抢占用：已有活动占用")
    own = conn.execute(
        """
        SELECT * FROM mold_claims
        WHERE mold_id = ? AND job_id = ? AND active = 1
        """,
        (mold_id, job_id),
    ).fetchone()
    if own:
        return {"ok": True, "claim_id": own["id"], "message": "已占用"}
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO mold_claims (mold_id, job_id, lane, claimed_by, claimed_at, active)
        VALUES (?,?,?,?,?,1)
        """,
        (mold_id, job_id, lane_val, operator, now),
    )
    conn.execute(
        "UPDATE molds SET status = '占用', last_job_id = ? WHERE id = ?",
        (job_id, mold_id),
    )
    job_svc.append_timeline(conn, job_id, "占模", f"模具 {mold['mold_code']} 车道 {lane_val}")
    conn.commit()
    return {"ok": True, "claim_id": cur.lastrowid}


def release_mold_claim(conn: sqlite3.Connection, job_id: int, operator: str) -> None:
    rows = conn.execute(
        "SELECT * FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchall()
    if not rows:
        return
    now = utc_now()
    for row in rows:
        conn.execute(
            """
            UPDATE mold_claims SET active = 0, released_at = ? WHERE id = ?
            """,
            (now, row["id"]),
        )
        conn.execute(
            "UPDATE molds SET status = '空闲' WHERE id = ?", (row["mold_id"],)
        )
    job_svc.append_timeline(conn, job_id, "释模", "模具占用已释放")
    conn.commit()


def start_pour(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    vacuum_kpa: float,
    clamp_ok: bool,
    operator: str,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_DRAFT, JOB_STATUS_POURING):
        raise RuleError("当前状态不允许开浇注")
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (job["mold_id"],)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    if not int(mold["vacuum_line_ok"]):
        raise RuleError("真空未达线禁开浇注")
    vac = vld.check_vacuum_reading(require_positive(vacuum_kpa, "真空度读数无效"))
    claim = conn.execute(
        "SELECT id FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchone()
    if not claim:
        raise RuleError("须先占模具再开浇注")
    if not clamp_ok:
        raise RuleError("现场未确认合模到位，禁开浇注")
    if not int(mold["clamp_sensor_ok"]):
        raise RuleError(
            f"模具 {mold['mold_code']} 合模传感器未到位：合模销（导柱）未到底、"
            "分型面仍有缝，禁开浇注；须知口诀只是提醒，不能把未到位写成已到位"
        )
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET status = ?, vacuum_kpa = ?, clamp_ok = 1, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (JOB_STATUS_POURING, vac, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "开浇注", f"真空 {vac} kPa")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def record_pour_weight(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    pour_weight_g: float,
    return_weight_g: float | None = None,
    operator: str,
    same_pen: bool = True,
) -> dict[str, Any]:
    """称重写口（resincast-03 口径甲：合模信号与重量同事务，未到位整包退回）。

    字段校验在事务外完成；事务内以 ``BEGIN IMMEDIATE`` 取写锁，重读工单
    状态/归档标记与**模具实时合模传感器**（不信可能陈旧的工单标记），
    然后写正式重量台账（同工单唯一）、更新正式重量行、在同一事务内扣减
    料桶并写称重时间线。销未到底时任一门禁失败都由 ``immediate_write``
    整体回滚：正式重量行零改、台账无行、料桶不扣、时间线不写，
    不存在影子克数，也不留半行给下一班。
    """
    pw = vld.check_pour_weight(require_positive(pour_weight_g, "浇注重量须为正"))
    rw = 0.0
    if return_weight_g is not None:
        rw = require_positive(return_weight_g, "回称重量须为正")
        if not same_pen:
            raise RuleError("浇注重量与余料回称须同笔对齐")

    with immediate_write(conn):
        job = job_svc.get_job(conn, job_id)
        if job["status"] != JOB_STATUS_POURING:
            raise RuleError("仅浇注中可记重量")
        if int(job["archived"]):
            raise RuleError("浇注归档后禁改配比点")
        # 核心门禁：事务内最新合模信号；缝在（传感器 0 或工单标记 0）即整包退回。
        job_svc.assert_clamp_seated(conn, job)

        dup = conn.execute(
            "SELECT id FROM pour_weight_entries WHERE job_id = ?", (job_id,)
        ).fetchone()
        if dup:
            raise RuleError("该工单已有正式浇注重量入账，禁止重复称重双双入账")

        now = utc_now()
        used_kg = pw / 1000.0
        pail_id = int(job["pail_id"]) if job.get("pail_id") else None
        clamp_sensor_ok = int(job.get("clamp_sensor_ok") or 0)
        try:
            conn.execute(
                """
                INSERT INTO pour_weight_entries
                    (job_id, mold_id, pour_weight_g, return_weight_g, pail_id,
                     deducted_kg, clamp_sensor_ok, operator, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    int(job["mold_id"]),
                    pw,
                    rw,
                    pail_id,
                    used_kg if pail_id is not None else 0.0,
                    clamp_sensor_ok,
                    operator,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # 并发双秤抢同一工单时，UNIQUE(job_id) 是最后一道硬锁。
            raise RuleError(
                "该工单已有正式浇注重量入账，禁止重复称重双双入账"
            ) from exc

        conn.execute(
            """
            UPDATE casting_jobs
            SET pour_weight_g = ?, return_weight_g = ?, updated_at = ?, operator = ?
            WHERE id = ?
            """,
            (pw, rw, now, operator, job_id),
        )
        if pail_id is not None:
            # 与正式重量同一事务扣桶；库存服务内部会再核一次合模边界。
            pail_svc.deduct_remain(
                conn,
                pail_id,
                used_kg,
                operator,
                job_id=job_id,
                commit=False,
            )
        job_svc.append_timeline(
            conn,
            job_id,
            "称重",
            f"浇注 {pw}g 回称 {rw}g（合模到位核验通过，合模信号与重量同事务入账）",
        )
    return job_svc.get_job(conn, job_id)


def enter_curing(
    conn: sqlite3.Connection, job_id: int, bay_id: int, operator: str
) -> dict[str, Any]:
    """进入固化与房位预约必须同一次事务（rc_f03 指标台/固化页一致性）。

    旧实现先提交工单“固化中”，再单独调房位分配；房位被占/探头断线等
    失败会留下“指标台固化块已跳、固化页却没有房位”的两套账。现在状态
    推进、合模复核、房位占用与入房事件在同一 ``BEGIN IMMEDIATE`` 事务内，
    任一失败整包回滚；带缝（未合模到位）的叶轮一律不得推进固化房。
    """
    with immediate_write(conn):
        job = job_svc.get_job(conn, job_id)
        if job["status"] != JOB_STATUS_POURING:
            raise RuleError("须先完成浇注段")
        if float(job["pour_weight_g"]) <= 0:
            raise RuleError("缺少浇注重量")
        job_svc.assert_clamp_seated(conn, job)

        now = utc_now()
        conn.execute(
            """
            UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
            """,
            (JOB_STATUS_CURING, now, operator, job_id),
        )
        job_svc.append_timeline(conn, job_id, "固化", "进入固化计时")
        # 房位分配参与同一事务：校验/占用/事件与工单状态同生共死。
        bay_svc.assign_job_to_bay(
            conn,
            bay_id=bay_id,
            job_id=job_id,
            operator=operator,
            commit=False,
        )
    return job_svc.get_job(conn, job_id)


def enter_demold(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_CURING:
        raise RuleError("须固化完成后方可待脱模")
    now = utc_now()
    if job.get("bay_id"):
        bay_svc.release_bay(conn, int(job["bay_id"]), operator)
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_DEMOLD, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "待脱模", "固化结束等待脱模")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def handle_wrong_pour(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    mode: str,
    operator: str,
) -> dict[str, Any]:
    """错浇处置：整模报废或影子隔离择一。"""
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("错浇处置仅适用于浇注或固化段")
    if mode not in ("scrap", "shadow"):
        raise RuleError("须选择整模报废或影子隔离")
    now = utc_now()
    st = JOB_STATUS_SCRAP if mode == "scrap" else JOB_STATUS_SHADOW
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ?, note = ?
        WHERE id = ?
        """,
        (st, now, operator, f"错浇处置:{mode}", job_id),
    )
    release_mold_claim(conn, job_id, operator)
    job_svc.append_timeline(conn, job_id, "错浇", st)
    conn.commit()
    return job_svc.get_job(conn, job_id)


def pre_demold_gate_for_next(
    conn: sqlite3.Connection, mold_id: int, operator: str
) -> None:
    """脱模未点检禁开下一模：检查同模具上一工单。"""
    mold = conn.execute("SELECT last_job_id FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold or not mold["last_job_id"]:
        return
    prev = conn.execute(
        "SELECT demold_checked, status FROM casting_jobs WHERE id = ?",
        (mold["last_job_id"],),
    ).fetchone()
    if not prev:
        return
    if prev["status"] == JOB_STATUS_DEMOLD and not int(prev["demold_checked"]):
        raise RuleError("脱模未点检禁开下一模")