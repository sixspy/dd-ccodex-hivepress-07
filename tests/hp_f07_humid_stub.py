"""hp_f07 失败测甲：蜂箱湿度计空桩未通，禁止写入正式湿度。

题号 hivepress-07。事故夹具「湿度计空桩未通却落正式湿度」先复现：
已封存桶批就绪，而 stub_hygrometer 通码 linked=0（未接通）。

钉死的不变量（独核07 / 蜂核07 同一句）：
    点名蜂箱湿度计空桩；未接通时，正式湿度区 nectar_samples 保持零新增行。

甲写法（本仓择定，禁止与乙影子匣交叉混写）：
    湿度空桩接通校验 与 正式湿度写入 同一数据库事务；未接通 -> 400 且零行。

红灯证据（修复前）：POST /api/samples 在 linked=0 时返回 200 并落正式湿度行。
"""
from __future__ import annotations

import pytest

from backend import humid_stub, store

from hp_f07_support import (
    ACCIDENT_FIXTURE_NAME,
    db_path,
    journal_verbs,
    patch_humid,
    post_sample,
    prepare_sealed_fill,
    sample_rows_db,
)


@pytest.fixture(name=ACCIDENT_FIXTURE_NAME)
def fixture_humid_unlinked_formal_rh(client, auth):
    """事故夹具「湿度计空桩未通却落正式湿度」。

    链上准备阶段接通湿度空桩以通过开场闸并完成封桶；随后把蜂箱湿度计空桩
    断开（linked=0，残留 last_rh 缓存保留），把系统置于「通码红、写口待写」
    的事故现场。返回桶批与断桩后的通码状态。
    """
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-ACCIDENT",
        fill_code="F-F07-ACCIDENT",
        drum_id=1,
    )
    r = patch_humid(client, auth, linked=False, last_rh=55.0)
    assert r.status_code == 200, r.text
    state = client.get("/api/stubs/humid", headers=auth).json()
    assert state["linked"] == 0
    return {
        "chain": chain,
        "fill_id": chain["fill_id"],
        "drum_id": chain["drum_id"],
        "humid": state,
    }


def test_accident_fixture_names_beehive_humid_stub(湿度计空桩未通却落正式湿度):
    """夹具本身必须点名蜂箱湿度计空桩且通码为未通，现场尚无正式湿度行。"""
    scene = 湿度计空桩未通却落正式湿度
    assert scene["humid"]["linked"] == 0
    assert callable(humid_stub.require_connected)
    assert sample_rows_db(scene["fill_id"]) == []


def test_unlinked_humid_stub_rejects_formal_humidity_write(
    client, auth, 湿度计空桩未通却落正式湿度
):
    """失败测甲主断言：未通仍写正式湿度 = 事故；修复后必须 400 且零新增行。"""
    scene = 湿度计空桩未通却落正式湿度
    fill_id = scene["fill_id"]
    assert sample_rows_db(fill_id) == []

    r = post_sample(client, auth, fill_id, moisture=17.6, brix=81.2)

    assert r.status_code == 400, (
        f"未通必须拒写正式湿度，实际 {r.status_code}: {r.text}"
    )
    detail = r.json().get("detail", "")
    assert "蜂箱湿度计空桩未接通" in detail, (
        f"拒写口径必须点名蜂箱湿度计空桩：{detail}"
    )

    # 正式湿度区保持零新增行（直连库核对，不只看 API 角标）
    assert sample_rows_db(fill_id) == []
    assert sample_rows_db() == []


def test_repeated_unlinked_writes_never_add_formal_rows(
    client, auth, 湿度计空桩未通却落正式湿度
):
    """连续多次未通采样压迫：每次拒写，正式湿度区始终零行。"""
    scene = 湿度计空桩未通却落正式湿度
    fill_id = scene["fill_id"]
    for i in range(6):
        r = post_sample(client, auth, fill_id, moisture=17.0 + i * 0.1, brix=81.0)
        assert r.status_code == 400, f"第 {i} 次未通写应被拒：{r.status_code} {r.text}"
        assert "蜂箱湿度计空桩未接通" in r.json()["detail"]
    assert len(sample_rows_db(fill_id)) == 0
    assert len(sample_rows_db()) == 0


def test_blocked_write_leaves_audit_trail_but_no_formal_humidity(
    client, auth, 湿度计空桩未通却落正式湿度
):
    """审计服务须留痕 humid.gate_blocked（点名空桩）；审计行不是正式湿度行。"""
    scene = 湿度计空桩未通却落正式湿度
    fill_id = scene["fill_id"]
    r = post_sample(client, auth, fill_id)
    assert r.status_code == 400

    journal = journal_verbs(client, auth, limit=200)
    blocked = [j for j in journal if j["verb"] == "humid.gate_blocked"]
    assert blocked, f"审计缺湿度拦截留痕，最近动作：{[j['verb'] for j in journal[:10]]}"
    assert any("蜂箱湿度计空桩" in (j.get("payload") or "") for j in blocked)
    assert sample_rows_db(fill_id) == []


def test_named_core_check_hive_humid_stub_unchanged(
    client, auth, 湿度计空桩未通却落正式湿度
):
    """独核07：须点名蜂箱湿度计空桩，未接通正式湿度保持不变。

    服务层直核通码裁定必须抛点名蜂箱湿度计空桩的 PolicyError；
    随后经 API 的正式写仍被拒，库内正式湿度行数前后不变。
    """
    scene = 湿度计空桩未通却落正式湿度
    fill_id = scene["fill_id"]
    conn = store.open_db(db_path())
    try:
        row = humid_stub.get_state(conn)
        assert row["linked"] == 0
        with pytest.raises(Exception) as ei:
            humid_stub.require_connected(conn)
        assert "蜂箱湿度计空桩未接通" in str(ei.value)
    finally:
        conn.close()

    before = len(sample_rows_db())
    r = post_sample(client, auth, fill_id, moisture=18.2, brix=80.5)
    assert r.status_code == 400
    after = len(sample_rows_db())
    assert before == after == 0, "蜂箱湿度计空桩未通，正式湿度必须保持不变"


def test_bee_check_humid_stub_unlinked_formal_rh_unchanged(client, auth):
    """蜂核07：蜂箱湿度计空桩未通，正式湿度保持不变（独立现场）。"""
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-BEE",
        fill_code="F-F07-BEE",
        drum_id=2,
        kg_filled=20.0,
    )
    fill_id = chain["fill_id"]
    assert patch_humid(client, auth, linked=False).status_code == 200
    assert client.get("/api/stubs/humid", headers=auth).json()["linked"] == 0

    assert sample_rows_db(fill_id) == []
    r = post_sample(client, auth, fill_id, moisture=19.0, brix=79.0)
    assert r.status_code == 400
    assert sample_rows_db(fill_id) == []
    # 通码不得被写口改成假绿
    assert client.get("/api/stubs/humid", headers=auth).json()["linked"] == 0


def test_linked_humid_with_reading_allows_formal_humidity(client, auth):
    """正向对照：蜂箱湿度计空桩真接通且有有效读数时，正式湿度可正常落行。"""
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-GREEN",
        fill_code="F-F07-GREEN",
        drum_id=3,
        kg_filled=15.0,
        humid_linked=True,
        humid_rh=52.0,
    )
    fill_id = chain["fill_id"]
    r = post_sample(client, auth, fill_id, moisture=17.5, brix=81.0)
    assert r.status_code == 200, r.text
    rows = sample_rows_db(fill_id)
    assert len(rows) == 1
    assert abs(rows[0]["moisture_pct"] - 17.5) < 1e-9
    assert rows[0]["source"] == "人工"
