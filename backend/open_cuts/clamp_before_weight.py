"""开切空桩：模具未合模到位禁记浇注重量。

规则已在主链路落地（resincast-03 / rc_f03，口径甲）：

* ``backend.casting.jobs.assert_clamp_seated`` 双信号门禁
  （工单 ``clamp_ok`` 标记 + ``molds.clamp_sensor_ok`` 实时传感器）；
* ``backend.actions_svc.record_pour_weight`` 在 ``BEGIN IMMEDIATE``
  同一事务内复核合模信号，未到位整包回滚，正式重量行零改、
  ``pour_weight_entries`` 无行、料桶不扣；
* ``backend.inventory.pails.deduct_remain`` 对带 ``job_id`` 的扣减
  再核合模边界，未合模克数不得扣桶；
* 并发由进程写锁 + SQLite 立即锁 + ``pour_weight_entries.job_id``
  唯一约束兜底，见 ``tests/rc_f03_pin_race.py`` 与
  ``scripts/race_rc_f03_clamp_duel.py``。

本注册桩保留给 ``/api/open-cuts`` 目录清单与未来的统一规则总线使用。
"""
from __future__ import annotations

from backend.open_cuts import register


@register("clamp_before_weight")
def enforce_stub(ctx: dict) -> None:
    """占位注册：实际强制逻辑见模块 docstring 指向的主链路服务。"""
    return None


def describe() -> str:
    return "模具未合模到位禁记浇注重量"
