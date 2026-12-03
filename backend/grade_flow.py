"""采样与定级出证。"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import humid_stub, optics_stub, store
from backend.mutex import acquire, release, require_holder
from backend.policy import PolicyError, assert_fill_sealed, grade_from_metrics


def list_samples(conn, fill_id: int | None = None) -> list[dict]:
    if fill_id is None:
        return store.fetchall(conn, "SELECT * FROM nectar_samples ORDER BY id DESC")
    return store.fetchall(
        conn,
        "SELECT * FROM nectar_samples WHERE fill_id=? ORDER BY seq",
        (fill_id,),
    )


def capture_sample(
    conn,
    *,
    fill_id: int,
    moisture_pct: float | None,
    brix: float | None,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not fill["sealed"]:
        raise PolicyError("未封存桶批禁止采样定级")

    source = "人工"
    if moisture_pct is None or brix is None:
        if not optics_stub.is_linked(conn):
            raise PolicyError("折光仪空桩未接通，禁止用本地缓存顶替实测")
        state = optics_stub.get_state(conn)
        if state.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        # 空桩只给糖度；湿度由人工补，或用 brix 反推示意水分上限
        brix = float(state["last_brix"]) if brix is None else float(brix)
        if moisture_pct is None:
            moisture_pct = max(16.0, 95.0 - brix)
        source = "折光仪"

    # ── hivepress-07 · 甲写法落库口径（择定，禁与乙影子湿度匣交叉混写）──────
    # 正式湿度写口先抢蜂箱湿度计空桩单例令牌 humid:stub：并发双请求争用时，
    # 败方在 acquire 处即得 409 并落 lost 痕迹，绝不进入正式行写入。
    lock_name = humid_stub.HUMID_WRITE_LOCK
    acquire(conn, lock_name, actor)
    sid = None
    try:
        require_holder(conn, lock_name, actor)
        # 接通校验与正式湿度写入必须在同一数据库事务：BEGIN IMMEDIATE 持写锁，
        # 事务内 读通码桥裁定 -> 分配 seq -> 插正式湿度行 -> 写审计 -> 一次提交。
        conn.execute("BEGIN IMMEDIATE")
        try:
            verdict = humid_stub.require_connected(conn)
            prev = store.fetchone(
                conn,
                "SELECT COALESCE(MAX(seq),0) AS m FROM nectar_samples WHERE fill_id=?",
                (fill_id,),
            )
            seq = int(prev["m"]) + 1 if prev else 1
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                """INSERT INTO nectar_samples(fill_id, seq, moisture_pct, brix, source, captured_at)
                   VALUES (?,?,?,?,?,?)""",
                (fill_id, seq, moisture_pct, brix, source, now),
            )
            sid = cur.lastrowid
            store.write_journal(
                conn,
                actor,
                "sample.capture",
                f"sample:{sid}",
                {
                    "moisture": moisture_pct,
                    "brix": brix,
                    "source": source,
                    "humid_code": verdict["code"],
                    "humid_rh": verdict["last_rh"],
                    "ruling": "jia-same-transaction",
                },
            )
            conn.commit()
        except PolicyError as gate_exc:
            # 未接通：回滚整个写事务 -> 正式湿度区保持零新增行；拦截审计独立留痕。
            conn.rollback()
            if "蜂箱湿度计空桩" in str(gate_exc):
                store.write_journal(
                    conn,
                    actor,
                    "humid.gate_blocked",
                    "humid:stub",
                    {
                        "fill_id": fill_id,
                        "reason": str(gate_exc),
                        "formal_rh_rows_added": 0,
                    },
                )
                conn.commit()
            raise
        except Exception:
            conn.rollback()
            raise
    finally:
        release(conn, lock_name, actor)
    return store.fetchone(conn, "SELECT * FROM nectar_samples WHERE id=?", (sid,))


def list_tickets(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        ORDER BY g.id DESC
        """,
    )


def get_ticket(conn, ticket_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed AS fill_sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        WHERE g.id=?
        """,
        (ticket_id,),
    )


def issue_ticket(
    conn,
    *,
    ticket_code: str,
    fill_id: int,
    as_shadow: bool,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not as_shadow:
        assert_fill_sealed(fill)

    samples = list_samples(conn, fill_id)
    if samples:
        latest = samples[-1]
        moisture = float(latest["moisture_pct"])
        brix = float(latest["brix"])
    elif as_shadow:
        # 影子证允许在封存前凭折光仪空桩读数开票，封存后升正
        if not optics_stub.is_linked(conn):
            raise PolicyError("折光仪空桩未接通，禁止开影子定级证")
        state = optics_stub.get_state(conn)
        if state.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        brix = float(state["last_brix"])
        moisture = max(16.0, 95.0 - brix)
    else:
        raise PolicyError("无采样记录，禁止出正式定级证")
    grade = grade_from_metrics(moisture, brix)

    lock_name = f"grade:fill:{fill_id}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        now = datetime.now(timezone.utc).isoformat()
        status = "影子" if as_shadow else "正式"
        cur = conn.execute(
            """INSERT INTO grade_tickets(
                 ticket_code, fill_id, grade, moisture_pct, brix, is_shadow, status, operator, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ticket_code,
                fill_id,
                grade,
                moisture,
                brix,
                1 if as_shadow else 0,
                status,
                actor,
                now,
            ),
        )
        tid = cur.lastrowid
        store.write_journal(
            conn,
            actor,
            "grade.issue",
            f"ticket:{tid}",
            {"grade": grade, "shadow": as_shadow},
        )
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, tid)


def promote_shadow(conn, ticket_id: int, actor: str) -> dict:
    """影子定级证在桶批封存后升正。"""
    ticket = get_ticket(conn, ticket_id)
    if not ticket:
        raise LookupError("定级证不存在")
    if not ticket["is_shadow"]:
        raise PolicyError("非影子证无需升正")
    if not ticket["fill_sealed"]:
        raise PolicyError("桶批尚未封存，影子证不得升正")
    lock_name = f"grade:fill:{ticket['fill_id']}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        conn.execute(
            "UPDATE grade_tickets SET is_shadow=0, status='正式' WHERE id=?",
            (ticket_id,),
        )
        store.write_journal(conn, actor, "grade.promote", f"ticket:{ticket_id}", {})
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, ticket_id)


def grade_board(conn) -> dict:
    rows = list_tickets(conn)
    formal = sum(1 for r in rows if not r["is_shadow"] and r["status"] == "正式")
    shadow = sum(1 for r in rows if r["is_shadow"])
    return {
        "ticket_count": len(rows),
        "formal_count": formal,
        "shadow_count": shadow,
        "sample_count": len(list_samples(conn)),
    }
