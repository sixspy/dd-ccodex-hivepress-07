"""hp_f07 失败测乙：蜂箱湿度计空桩桥不得把「未通」映成「可回填假绿」。

分册二（湿度通码假绿册）：盯空桩桥的通码裁定。
修复前代码里湿度写口根本不读湿度通码，stub_hygrometer 上残留的 last_rh
缓存还可能被下游当成可用湿度回填——这就是「未通映成可回填假绿」的海市蜃楼。

本测试钉死桥裁定的唯一真绿口径：
    green / backfill_allowed 仅当 linked=1 且 last_rh 是 [0,100] 内有效读数；
    linked=0（哪怕带着残留 rh）或 linked=1 但无有效读数，一律未通、禁回填。

红灯证据（修复前）：humid_stub.bridge_verdict 不存在；GET /api/stubs/humid
响应没有诚实裁定字段；未通带缓存 rh 时采样仍 200 落正式湿度。
"""
from __future__ import annotations

import math

import pytest

from backend import humid_stub

from hp_f07_support import (
    patch_humid,
    post_sample,
    prepare_sealed_fill,
    sample_rows_db,
)


def test_bridge_maps_unlinked_row_with_stale_rh_to_not_green():
    """linked=0 且残留 last_rh=88（缓存）：桥必须裁定未通、不可回填。"""
    verdict = humid_stub.bridge_verdict(
        {"id": 1, "linked": 0, "last_rh": 88.0, "updated_at": "2026-12-03T00:00:00+00:00"}
    )
    assert verdict["code"] == "未通"
    assert verdict["linked"] == 0
    assert verdict["green"] is False
    assert verdict["connected"] is False
    assert verdict["backfill_allowed"] is False
    assert "未接通" in verdict["reason"]


def test_bridge_maps_missing_row_to_not_green():
    assert humid_stub.bridge_verdict(None)["green"] is False
    assert humid_stub.bridge_verdict({})["backfill_allowed"] is False


@pytest.mark.parametrize("bad_rh", [None, float("nan"), 101.0, -1.0, "abc"])
def test_bridge_linked_but_invalid_reading_is_fake_green(bad_rh):
    """通码翻成接通但读数缺失/越界/脏值：不得判真绿（堵通码假绿）。"""
    row = {"id": 1, "linked": 1, "last_rh": bad_rh}
    verdict = humid_stub.bridge_verdict(row)
    assert verdict["green"] is False, f"坏读数 {bad_rh!r} 不得判绿：{verdict}"
    assert verdict["backfill_allowed"] is False
    assert verdict["code"] == "未通"


def test_bridge_true_connected_with_valid_reading_is_green():
    verdict = humid_stub.bridge_verdict({"linked": 1, "last_rh": 52.5})
    assert verdict["green"] is True
    assert verdict["backfill_allowed"] is True
    assert verdict["code"] == "通"
    assert math.isclose(verdict["last_rh"], 52.5)


def test_api_humid_state_reports_honest_gate_on_fresh_stub(client, auth):
    """空桩初始态 linked=0/last_rh=NULL：桥页数据必须自带诚实裁定。"""
    state = client.get("/api/stubs/humid", headers=auth).json()
    assert state["linked"] == 0
    assert state["green"] is False
    assert state["backfill_allowed"] is False
    assert state["gate_code"] == "未通"


def test_api_unlinked_with_cached_rh_still_reports_not_green(client, auth):
    """断开通码但保留缓存 rh：API 状态不得把它映成可回填绿。"""
    r = patch_humid(client, auth, linked=True, last_rh=55.0)
    assert r.status_code == 200
    r = patch_humid(client, auth, linked=False, last_rh=88.0)
    assert r.status_code == 200
    state = r.json()
    assert state["linked"] == 0
    assert state["last_rh"] == 88.0  # 缓存读数保留可审计
    assert state["green"] is False
    assert state["backfill_allowed"] is False
    assert state["gate_code"] == "未通"


def test_dashboard_humid_block_carries_honest_verdict(client, auth):
    """总览 /api/dashboard 的 humid 块同样不得带假绿。"""
    dash = client.get("/api/dashboard", headers=auth).json()
    humid = dash["humid"]
    assert humid["linked"] == 0
    assert humid["green"] is False
    assert humid["backfill_allowed"] is False


def test_stale_cached_rh_cannot_backfill_formal_humidity(client, auth):
    """端到端海市蜃楼：未通 + 高缓存 rh，写口必须拒写且正式湿度零新增。

    显式给水分/糖度（绕开折光仪派生），专门压湿度通码桥：
    任何把残留 rh 当实测回填的路径都必须被甲写法事务闸拦下。
    """
    chain = prepare_sealed_fill(
        client,
        auth,
        session_code="EX-F07-MIRAGE",
        fill_code="F-F07-MIRAGE",
        drum_id=1,
        kg_filled=25.0,
    )
    fill_id = chain["fill_id"]
    assert patch_humid(client, auth, linked=False, last_rh=91.0).status_code == 200

    before = sample_rows_db(fill_id)
    assert before == []
    r = post_sample(client, auth, fill_id, moisture=16.2, brix=82.0)
    assert r.status_code == 400
    assert "蜂箱湿度计空桩未接通" in r.json()["detail"]
    assert sample_rows_db(fill_id) == []

    # 桥裁定在写后仍是未通假绿被否决状态，通码没有被写口偷偷翻绿
    state = client.get("/api/stubs/humid", headers=auth).json()
    assert state["linked"] == 0 and state["green"] is False


def test_bridge_gate_and_write_share_same_verdict(client, auth):
    """桥裁定与写口闸必须是同一个函数口径，禁止两处各写一套（防一处注释救齐）。"""
    import inspect

    src = inspect.getsource(humid_stub.require_connected)
    assert "bridge_verdict" in src or "gate(" in src
    # grade_flow 写口必须调用湿度空桩接通闸，而不是只改 source 角标
    from backend import grade_flow

    gsrc = inspect.getsource(grade_flow.capture_sample)
    assert "humid_stub" in gsrc
    assert "require_connected" in gsrc or "gate(" in gsrc
    assert "HUMID_WRITE_LOCK" in gsrc or "humid:stub" in gsrc
