"""hp_f07 争用失败测：压蜂箱湿度计空桩令牌 humid:stub。

并发双请求争抢同一枚湿度空桩令牌；令牌败方只允许拿到 409/拒写痕迹，
**正式湿度行不得新增**。胜方在「接通校验 + 正式湿度写入」同一事务内落一行。

三层压法：
1. 确定性令牌败方：第二写账号先持 humid:stub 令牌，keeper 写口必须 409 且零行；
2. 同步爆发：N 个双账号请求在 Barrier 后齐发，核对 行数 == 200 胜方数、无 5xx；
3. 未通叠加争用：全部拒写（400 闸 / 409 令牌），正式湿度区零行。

配套压测脚本：scripts/race_hp_f07_humid.py（64 轮双发 + 爆发，调用数 > 110）。

红灯证据（修复前）：采样写口没有 humid:stub 令牌，共享连接并发写产生
500 / UNIQUE(seq) 冲突，且 /api/mutex 里没有任何 humid:stub 痕迹。
"""
from __future__ import annotations

import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from hp_f07_support import (
    HUMID_LOCK,
    ensure_writer,
    humid_traces,
    patch_humid,
    post_sample,
    prepare_sealed_fill,
    sample_rows_db,
)

BURST_N = 32


def _synchronized_burst(client, headers_a, headers_b, fill_id, n):
    """n 个请求在同一 Barrier 后齐发，双账号交替，返回状态码列表。"""
    barrier = threading.Barrier(n)

    def fire(i):
        barrier.wait()
        headers = headers_a if i % 2 == 0 else headers_b
        r = post_sample(
            client,
            headers,
            fill_id,
            moisture=17.4 + i * 0.002,
            brix=81.0 + i * 0.001,
            timeout=60,
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(fire, range(n)))


def test_deterministic_token_loser_writes_no_formal_row(client, auth):
    """持令牌者在场时，另一写账号的正式湿度写必须被令牌挡下（409，零新增）。"""
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-TOKEN-HOLD",
        fill_code="F-F07-TOKEN-HOLD",
        drum_id=1,
        kg_filled=30.0,
    )
    fill_id = chain["fill_id"]
    writer = ensure_writer(client, login_name="rh-token-holder", display="湿度持令牌员")

    # 第二账号先占住 humid:stub 单例令牌（TTL 内不释放）
    acq = client.post("/api/mutex/acquire", headers=writer, json={"lock_name": HUMID_LOCK})
    assert acq.status_code == 200, acq.text
    assert acq.json()["holder"] == "rh-token-holder"

    before = len(sample_rows_db(fill_id))
    loser = post_sample(client, auth, fill_id, moisture=17.7, brix=81.1)
    assert loser.status_code == 409, loser.text
    assert "互斥锁被占用" in loser.json()["detail"]
    # 败方正式湿度行不得新增
    assert len(sample_rows_db(fill_id)) == before == 0

    # 令牌分册留下 keeper 视角的 lost 痕迹
    traces = humid_traces(client, auth, HUMID_LOCK)
    lost_keeper = [t for t in traces if t["outcome"] == "lost" and t["actor"] == "keeper"]
    assert lost_keeper, f"缺 keeper 的 humid:stub lost 痕迹：{traces[:5]}"

    # 释放令牌，避免影响同库后续（每个测试独立库，这里仍显式释放）
    rel = client.post("/api/mutex/release", headers=writer, json={"lock_name": HUMID_LOCK})
    assert rel.status_code == 200, rel.text


def test_race_humid_stub_token_burst_loser_adds_no_formal_row(client, auth):
    """同步爆发争用：行数恒等于胜方数；任何败方都不落正式湿度行；无 5xx。

    TestClient 进程内调度可能让 32 个请求近乎串行（此时全部 200 也正确——
    每个胜方恰好一行）；真实令牌败方的确定性断言见
    test_deterministic_token_loser... 与 test_atomic_humid_token_arbitrates...。
    """
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-RACE-BURST",
        fill_code="F-F07-RACE-BURST",
        drum_id=1,
        kg_filled=80.0,
    )
    fill_id = chain["fill_id"]
    writer = ensure_writer(client)
    assert sample_rows_db(fill_id) == []

    statuses = _synchronized_burst(client, auth, writer, fill_id, BURST_N)
    counts = Counter(statuses)

    assert not [s for s in statuses if s >= 500], f"并发写出现服务端错误：{statuses}"
    assert set(statuses) <= {200, 409}, f"只允许胜方 200 / 令牌败方 409：{Counter(statuses)}"

    rows = sample_rows_db(fill_id)
    winners = counts.get(200, 0)
    # 败方正式湿度行不得新增：库内每行都对应一个 200 胜方
    assert len(rows) == winners, f"正式湿度行 {len(rows)} != 胜方 {winners}"
    seqs = sorted(r["seq"] for r in rows)
    assert seqs == list(range(1, winners + 1)), f"seq 必须连续无重复：{seqs}"

    traces = humid_traces(client, auth, HUMID_LOCK)
    lost = [t for t in traces if t["outcome"] == "lost"]
    won = [t for t in traces if t["outcome"] == "won"]
    assert len(lost) >= counts.get(409, 0)
    assert len(won) >= winners
    assert all(t["lock_name"] == HUMID_LOCK for t in traces)


def test_atomic_humid_token_arbitrates_concurrent_claim(client):
    """服务层直压令牌：N 个独立连接/账号同时抢 humid:stub，恰好 1 胜 N-1 败。

    这是争用裁定的确定性核心：mutex.acquire 的 BEGIN IMMEDIATE 原子占位保证
    并发声明不会出现两个胜方；败方抛 409 并落 lost 痕迹。
    """
    import sqlite3

    from fastapi import HTTPException

    from backend import mutex, store
    from hp_f07_support import db_path

    n = 8
    barrier = threading.Barrier(n)
    outcomes: list[str] = []
    outcomes_lock = threading.Lock()

    def claim(i):
        conn = store.open_db(db_path())
        try:
            barrier.wait()
            try:
                mutex.acquire(conn, HUMID_LOCK, f"racer-atom-{i}")
                with outcomes_lock:
                    outcomes.append("won")
            except HTTPException as e:
                with outcomes_lock:
                    outcomes.append(f"lost:{e.status_code}")
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(claim, range(n)))

    assert Counter(outcomes) == Counter({"won": 1, **{f"lost:409": n - 1}}), outcomes
    # 痕迹分册：8 条 won/lost 均落在 humid:stub
    conn = sqlite3.connect(str(db_path()))
    try:
        tr = conn.execute(
            "SELECT outcome, COUNT(*) FROM mutex_traces WHERE lock_name=? GROUP BY outcome",
            (HUMID_LOCK,),
        ).fetchall()
    finally:
        conn.close()
    counts = dict(tr)
    assert counts.get("won", 0) >= 1 and counts.get("lost", 0) >= n - 1


def test_race_while_humid_unlinked_all_rejected_zero_rows(client, auth):
    """争用 + 未通叠加：无论抢到令牌与否，正式湿度区一行都不得新增。"""
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-RACE-RED",
        fill_code="F-F07-RACE-RED",
        drum_id=2,
        kg_filled=20.0,
    )
    fill_id = chain["fill_id"]
    writer = ensure_writer(client, login_name="rh-racer-red", display="湿度争用员乙")
    assert patch_humid(client, auth, linked=False, last_rh=70.0).status_code == 200

    statuses = _synchronized_burst(client, auth, writer, fill_id, 12)

    assert not [s for s in statuses if s >= 500], statuses
    assert all(s in (400, 409) for s in statuses), statuses
    assert sample_rows_db(fill_id) == []
    assert sample_rows_db() == []
    # 审计留痕：未通闸拦截事件至少一条
    journal = client.get("/api/journal", headers=auth, params={"limit": 200}).json()
    assert any(j["verb"] == "humid.gate_blocked" for j in journal)


def test_race_token_is_per_humidity_stub_singleton(client, auth):
    """令牌名钉死为蜂箱湿度计空桩单例令牌 humid:stub（不是采样角标之类旁路）。"""
    from backend import humid_stub

    assert humid_stub.HUMID_WRITE_LOCK == "humid:stub"
    assert HUMID_LOCK == "humid:stub"
