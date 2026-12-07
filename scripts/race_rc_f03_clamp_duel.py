#!/usr/bin/env python3
"""race_rc_f03_clamp_duel.py — resincast-03 双地磅对打未合严称重。

场景
----
MOLD-A-01（双叶面叶轮）分型面留缝、合模销未到底（clamp_sensor_ok=0），
两台地磅在同一瞬间把各自克数 POST 到 ``/api/actions/pour-weight``。
本脚本：

1. 登录拿令牌（或用 --token / RC_F03_TOKEN）；
2. 快照工单、料桶、指标、固化房位；
3. 直接把库中 MOLD-A-01 的合模传感器置 0，复现“缝还在”；
4. 用屏障让两个线程并发发出两笔称重请求（独立 HTTP 连接）；
5. 复核正式重量行、料桶余量、房位预约与指标瓦片；
6. 给出裁决：``DUEL_BLOCKED``（两笔均被合模门禁整笔退回）或
   ``FAKE_GREEN_DOUBLE_BOOKED``（有克数入账/扣桶/房位变化，假绿）。

退出码：裁决通过为 0，发现假绿为 2，脚本自身错误为 1。

示例
----
    # 先起栈：RESINCAST_DB=/tmp/rc_f03_live.db \\
    #   .venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 13711
    .venv/bin/python scripts/race_rc_f03_clamp_duel.py \\
        --base-url http://127.0.0.1:13711 --db /tmp/rc_f03_live.db

    # 打 docker 栈（宿主映射端口 13913，库在卷内，可用 --no-inject-seam
    # 由现场先把传感器置 0，或把容器内 sqlite 库拷出后用 --db 指定）：
    python scripts/race_rc_f03_clamp_duel.py --base-url http://127.0.0.1:13913 --no-inject-seam
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / "data" / "resincast.sqlite3"
MOLD_CODE = "MOLD-A-01"


class ApiError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ApiError(exc.code, body) from exc


def inject_seam(db_path: Path, mold_code: str) -> dict[str, Any]:
    """直接把模具实时合模传感器置 0，复现销未到底/分型面有缝。"""
    if not db_path.exists():
        return {"injected": False, "reason": f"数据库文件不存在：{db_path}（跳过直接置缝）"}
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        row = conn.execute(
            "SELECT id, mold_code, clamp_sensor_ok, status FROM molds WHERE mold_code = ?",
            (mold_code,),
        ).fetchone()
        if not row:
            return {"injected": False, "reason": f"库中没有模具 {mold_code}"}
        before = int(row[2])
        conn.execute("UPDATE molds SET clamp_sensor_ok = 0 WHERE mold_code = ?", (mold_code,))
        conn.commit()
        return {
            "injected": True,
            "mold_id": int(row[0]),
            "mold_code": row[1],
            "sensor_before": before,
            "sensor_after": 0,
            "mold_status": row[3],
        }
    finally:
        conn.close()


def restore_sensor(db_path: Path, mold_code: str) -> None:
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        conn.execute("UPDATE molds SET clamp_sensor_ok = 1 WHERE mold_code = ?", (mold_code,))
        conn.commit()
    finally:
        conn.close()


def snapshot(base_url: str, token: str, job_id: int) -> dict[str, Any]:
    job_resp = http_json(base_url, "GET", f"/api/jobs/{job_id}", token=token)
    job = job_resp["job"]
    pails = http_json(base_url, "GET", "/api/inventory/pails", token=token)["items"]
    metrics = http_json(base_url, "GET", "/api/metrics/summary", token=token)
    bays = http_json(base_url, "GET", "/api/cure/bays", token=token)["items"]
    pail = next((p for p in pails if int(p["id"]) == int(job.get("pail_id") or -1)), None)
    bay = next((b for b in bays if b.get("current_job_id") == job_id), None)
    return {"job": job, "pail": pail, "tiles": metrics["tiles"], "bay": bay, "bays": bays}


def duel_post(base_url: str, token: str, job_id: int, grams: float, barrier: threading.Barrier,
             results: list[dict[str, Any]], index: int) -> None:
    barrier.wait(timeout=15)
    started = time.monotonic()
    try:
        resp = http_json(
            base_url,
            "POST",
            "/api/actions/pour-weight",
            token=token,
            payload={"job_id": job_id, "pour_weight_g": grams, "return_weight_g": None},
            timeout=20,
        )
        results.append({
            "scale": index, "grams": grams, "ok": True,
            "status": 200, "elapsed_ms": round((time.monotonic() - started) * 1000),
            "weight_g": resp.get("job", {}).get("pour_weight_g"),
        })
    except ApiError as exc:
        try:
            detail = json.loads(exc.body)
            message = detail.get("error", exc.body)
        except json.JSONDecodeError:
            message = exc.body
        results.append({
            "scale": index, "grams": grams, "ok": False,
            "status": exc.status, "error": message,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        })
    except Exception as exc:  # noqa: BLE001 - 脚本要把任何对打异常都呈现在裁决里
        results.append({
            "scale": index, "grams": grams, "ok": False,
            "status": None, "error": f"{type(exc).__name__}: {exc}",
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="rc_f03 双地磅未合严称重对打脚本")
    parser.add_argument("--base-url", default=os.environ.get("RC_F03_BASE_URL", "http://127.0.0.1:13711"))
    parser.add_argument("--db", default=os.environ.get("RESINCAST_DB", str(DEFAULT_DB)),
                        help="服务使用的 SQLite 库路径，用于直接置缝/恢复传感器")
    parser.add_argument("--job-id", type=int, default=1)
    parser.add_argument("--mold-code", default=MOLD_CODE)
    parser.add_argument("--user", default=os.environ.get("RC_F03_USER", "cast01"))
    parser.add_argument("--password", default=os.environ.get("RC_F03_PASS", "cast01"))
    parser.add_argument("--token", default=os.environ.get("RC_F03_TOKEN"))
    parser.add_argument("--grams", default="1280,1360", help="两台地磅各自的克数，逗号分隔")
    parser.add_argument("--no-inject-seam", action="store_true", help="不直接改库，假定传感器已未到位")
    parser.add_argument("--restore-sensor", action="store_true", help="对打结束后把传感器恢复为到位")
    args = parser.parse_args(argv)

    grams_list = [float(x) for x in args.grams.split(",") if x.strip()]
    if len(grams_list) != 2:
        print("ERROR: --grams 需要两个逗号分隔的克数，例如 1280,1360")
        return 1
    db_path = Path(args.db)

    print("=" * 72)
    print("resincast-03 · race_rc_f03_clamp_duel 双地磅对打未合严称重")
    print(f"  base_url = {args.base_url}")
    print(f"  db       = {db_path}")
    print(f"  job_id   = {args.job_id} · mold = {args.mold_code}")
    print(f"  grams    = 地磅A {grams_list[0]}g / 地磅B {grams_list[1]}g")
    print("=" * 72)

    try:
        token = args.token
        if not token:
            login = http_json(
                args.base_url, "POST", "/api/login",
                payload={"username": args.user, "password": args.password},
            )
            token = login["token"]
            print(f"[登录] {login['user']['username']} 成功")
    except Exception as exc:  # noqa: BLE001
        print(f"[FATAL] 无法登录/连接服务：{type(exc).__name__}: {exc}")
        print("        请先启动后端，例如：")
        print("        RESINCAST_DB=/tmp/rc_f03_live.db .venv/bin/uvicorn "
              "backend.main:app --host 127.0.0.1 --port 13711")
        return 1

    before = snapshot(args.base_url, token, args.job_id)
    bj = before["job"]
    bp = before["pail"]
    print(f"[快照-前] 工单 {bj['job_code']} 状态={bj['status']} "
          f"clamp_ok(标记)={bj.get('clamp_ok')} pour_weight={bj.get('pour_weight_g')}g "
          f"bay_id={bj.get('bay_id')}")
    if bp:
        print(f"[快照-前] 料桶 {bp['pail_code']} remain={bp['remain_kg']}")
    print(f"[快照-前] 指标瓦片 在浇注={before['tiles'].get('在浇注')} "
          f"固化中={before['tiles'].get('固化中')}；"
          f"固化页当前预约工单={[b.get('job_code') for b in before['bays'] if b.get('current_job_id')]}")

    seam_info: dict[str, Any] = {}
    if not args.no_inject_seam:
        seam_info = inject_seam(db_path, args.mold_code)
        if seam_info.get("injected"):
            print(f"[置缝] {seam_info['mold_code']} 传感器 {seam_info['sensor_before']} "
                  f"-> {seam_info['sensor_after']}（合模销未到底，分型面可伸进一张纸）")
        else:
            print(f"[置缝] 跳过：{seam_info.get('reason')}")
    else:
        print("[置缝] --no-inject-seam：假定现场传感器已是未到位状态")

    # 给服务一个看到提交的时间（直接写库与服务连接之间）。
    time.sleep(0.2)

    results: list[dict[str, Any]] = []
    barrier = threading.Barrier(2)
    threads = [
        threading.Thread(target=duel_post, args=(args.base_url, token, args.job_id, grams_list[0],
                                                barrier, results, 1), name="scale-A"),
        threading.Thread(target=duel_post, args=(args.base_url, token, args.job_id, grams_list[1],
                                                barrier, results, 2), name="scale-B"),
    ]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    duel_wall_ms = round((time.monotonic() - t0) * 1000)

    print("-" * 72)
    for r in sorted(results, key=lambda x: x["scale"]):
        if r["ok"]:
            print(f"[地磅{r['scale']}] {r['grams']}g -> HTTP {r['status']} 入账重量={r['weight_g']}g "
                  f"({r['elapsed_ms']}ms)  <<< 假绿信号")
        else:
            print(f"[地磅{r['scale']}] {r['grams']}g -> HTTP {r['status']} 被拒：{r['error']} "
                  f"({r['elapsed_ms']}ms)")
    print(f"[对打] 双请求墙钟 {duel_wall_ms}ms，回收结果 {len(results)}/2")

    time.sleep(0.3)
    after = snapshot(args.base_url, token, args.job_id)
    aj = after["job"]
    ap = after["pail"]
    print("-" * 72)
    print(f"[快照-后] 工单 {aj['job_code']} 状态={aj['status']} pour_weight={aj.get('pour_weight_g')}g "
          f"return_weight={aj.get('return_weight_g')}g bay_id={aj.get('bay_id')}")
    if ap and bp:
        print(f"[快照-后] 料桶 {ap['pail_code']} remain={ap['remain_kg']}kg（前 {bp['remain_kg']}kg）")
    print(f"[快照-后] 指标瓦片 在浇注={after['tiles'].get('在浇注')} "
          f"固化中={after['tiles'].get('固化中')}；"
          f"固化页当前预约工单={[b.get('job_code') for b in after['bays'] if b.get('current_job_id')]}")

    # ---- 裁决 ----
    checks: list[tuple[str, bool, str]] = []
    both_rejected = len(results) == 2 and all(
        (not r["ok"]) and r.get("status") == 400 and "合模" in str(r.get("error", ""))
        for r in results
    )
    checks.append(("两台地磅请求均被合模门禁 400 拒绝", both_rejected,
                   "存在成功入账或非合模错误" if not both_rejected else "两笔均退回"))

    weight_unchanged = float(aj.get("pour_weight_g") or 0) == float(bj.get("pour_weight_g") or 0)
    checks.append(("正式重量行克数零改", weight_unchanged,
                   f"{bj.get('pour_weight_g')} -> {aj.get('pour_weight_g')}"))

    pail_unchanged = (bp is None or ap is None or
                      abs(float(ap["remain_kg"]) - float(bp["remain_kg"])) < 1e-9)
    checks.append(("料桶余量原封不动", pail_unchanged,
                   f"{bp['remain_kg'] if bp else '?'} -> {ap['remain_kg'] if ap else '?'}"))

    bay_unchanged = (aj.get("bay_id") == bj.get("bay_id")) and (after["bay"] is None or before["bay"] is not None)
    checks.append(("固化房位未因对打新增预约", bay_unchanged,
                   f"bay_id {bj.get('bay_id')} -> {aj.get('bay_id')}"))

    tile_stable = after["tiles"].get("在浇注") == before["tiles"].get("在浇注")
    checks.append(("指标台在浇注瓦片不加一", tile_stable,
                   f"{before['tiles'].get('在浇注')} -> {after['tiles'].get('在浇注')}"))

    print("-" * 72)
    all_ok = True
    for name, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}（{detail}）")
        all_ok = all_ok and ok

    if args.restore_sensor:
        restore_sensor(db_path, args.mold_code)
        print(f"[复位] 已将 {args.mold_code} 传感器恢复为到位（仅恢复传感器位，不补记任何重量）")

    print("=" * 72)
    if all_ok:
        print("VERDICT: DUEL_BLOCKED —— 缝还在，两笔克数整笔消失，正式行/料桶/房位/指标全部未动。")
        return 0
    print("VERDICT: FAKE_GREEN_DOUBLE_BOOKED —— 未合严称重出现入账/扣桶/房位变化，存在假绿或争用缺口！")
    return 2


if __name__ == "__main__":
    sys.exit(main())
