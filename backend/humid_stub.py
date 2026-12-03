"""蜂箱湿度计空桩（hivepress-07 · 湿度通码册）。

唯一通码事实表 ``stub_hygrometer``（单行 id=1）。本模块是空桩桥：把原始行
映成通码裁定 :func:`bridge_verdict`，口径只有一条——

    真绿（green / backfill_allowed）= linked=1 且 last_rh 是 [0,100] 内有效读数。

``linked=0``（哪怕残留 last_rh 缓存）或 ``linked=1`` 但无有效读数，一律裁定
未通、禁止把缓存/缺读映成可回填假绿。

落库裁定择定 **甲写法**（与乙「影子湿度匣」二选一，本枪不交叉混写、不开旁路）：
湿度空桩接通校验与正式湿度写入（``nectar_samples``）在同一数据库事务内完成，
并由单例令牌 :data:`HUMID_WRITE_LOCK`（``humid:stub``）串行争用；未接通时
正式湿度区保持零新增行。
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from backend import store
from backend.policy import PolicyError

#: 蜂箱湿度计空桩单例令牌（争用失败测压的令牌名，痕迹落 mutex_traces）。
HUMID_WRITE_LOCK = "humid:stub"

#: 相对湿度物理量程（%RH），越界/脏值一律不算有效实测。
RH_MIN = 0.0
RH_MAX = 100.0


def ensure(conn) -> None:
    if not store.fetchone(conn, "SELECT id FROM stub_hygrometer WHERE id=1"):
        conn.execute(
            "INSERT INTO stub_hygrometer(id, linked, last_rh, updated_at) VALUES (1,0,NULL,NULL)"
        )


def _coerce_rh(raw) -> float | None:
    if raw is None:
        return None
    try:
        rh = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(rh) or math.isinf(rh):
        return None
    return rh


def bridge_verdict(row: dict | None) -> dict:
    """空桩桥裁定：原始 ``stub_hygrometer`` 行 -> 诚实通码。

    这是「湿度通码假绿分册」的唯一映射口径，写口闸与桥页都必须消费它，
    禁止在别处另写一套（更禁止用一处注释/角标把三红救齐）。
    返回同时给 ``code`` 与 ``gate_code``（同一通码，供服务/页面两种消费）。
    """
    if not row:
        return {
            "code": "未通",
            "gate_code": "未通",
            "linked": 0,
            "last_rh": None,
            "green": False,
            "connected": False,
            "backfill_allowed": False,
            "reason": "蜂箱湿度计空桩无记录",
        }

    linked = 1 if int(row.get("linked") or 0) == 1 else 0
    rh = _coerce_rh(row.get("last_rh"))
    reading_ok = rh is not None and RH_MIN <= rh <= RH_MAX

    if linked == 1 and reading_ok:
        code = "通"
        return {
            "code": code,
            "gate_code": code,
            "linked": 1,
            "last_rh": rh,
            "green": True,
            "connected": True,
            "backfill_allowed": True,
            "reason": "",
        }

    code = "未通"
    if linked == 0:
        if rh is not None:
            reason = "蜂箱湿度计空桩未接通，残留缓存湿度不得顶替实测"
        else:
            reason = "蜂箱湿度计空桩未接通"
    else:
        reason = "湿度通码虽为接通但无有效相对湿度读数，属空桩假绿"

    return {
        "code": code,
        "gate_code": code,
        "linked": linked,
        "last_rh": rh,
        "green": False,
        "connected": False,
        "backfill_allowed": False,
        "reason": reason,
    }


def gate(conn) -> dict:
    """事务内读取通码并出裁定（不提交、不切事务，供甲写法同事务校验）。"""
    row = store.fetchone(conn, "SELECT * FROM stub_hygrometer WHERE id=1")
    return bridge_verdict(row)


def require_connected(conn) -> dict:
    """写口闸：未诚实接通即抛 :class:`PolicyError`（路由映射 400）。"""
    verdict = gate(conn)
    if not verdict["green"]:
        raise PolicyError(f"{verdict['reason']}，禁止写入正式湿度")
    return verdict


def get_state(conn) -> dict:
    ensure(conn)
    conn.commit()
    row = store.fetchone(conn, "SELECT * FROM stub_hygrometer WHERE id=1") or {}
    state = dict(row)
    # 附带桥裁定字段，供空桩桥页/总览直接渲染真绿或假红。
    state.update(bridge_verdict(row))
    return state


def patch_state(conn, linked: bool, last_rh: float | None, actor: str) -> dict:
    ensure(conn)
    linked_flag = 1 if linked else 0
    rh = _coerce_rh(last_rh)
    if linked_flag == 1:
        if rh is None or not (RH_MIN <= rh <= RH_MAX):
            raise PolicyError("接通蜂箱湿度计须提供 0–100 的有效相对湿度读数")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE stub_hygrometer SET linked=?, last_rh=?, updated_at=? WHERE id=1",
        (linked_flag, rh, now),
    )
    verdict = bridge_verdict(
        {"id": 1, "linked": linked_flag, "last_rh": rh, "updated_at": now}
    )
    store.write_journal(
        conn,
        actor,
        "stub.hygrometer",
        "humid",
        {
            "linked": linked_flag,
            "rh": rh,
            "gate_code": verdict["code"],
            "green": verdict["green"],
        },
    )
    conn.commit()
    return get_state(conn)


def is_linked(conn) -> bool:
    """开场闸沿用的通码判定：必须是桥裁定的真绿（通码 + 有效读数）。"""
    return bool(gate(conn)["green"])
