"""hivepress-07 三个红闸测试共用的夹具与链上助手。

题号 hivepress-07；能力主链：「湿度计空桩未通禁写正式湿度」。
本模块只服务 tests/hp_f07_*.py，不参与 pytest 收集（文件名非 test_ 前缀）。

落库口径在本仓择定 **甲写法**：
  湿度空桩接通校验 与 正式湿度写入（nectar_samples）必须在同一数据库事务内，
  未接通时正式湿度区保持零新增行；并发争用由 humid:stub 令牌裁定败方。
不实现乙写法的影子湿度匣，两路不交叉混写。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from backend import identity, store

ROOT = Path(__file__).resolve().parents[1]

# 事故夹具的标准名号（任务书点名「湿度计空桩未通却落正式湿度」）
ACCIDENT_FIXTURE_NAME = "湿度计空桩未通却落正式湿度"

HUMID_LOCK = "humid:stub"
SECOND_WRITER = "rh-racer"
SECOND_WRITER_PASS = "hive-demo"


def db_path() -> Path:
    """conftest 的 client 夹具用 monkeypatch 把 HIVEPRESS_DB 指到临时库。"""
    env = os.environ.get("HIVEPRESS_DB")
    return Path(env) if env else store.DEFAULT_DB


def login_headers(client, login_name: str = "keeper", password: str = "hive-demo") -> dict:
    r = client.post(
        "/api/login", json={"login_name": login_name, "password": password}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def ensure_writer(
    client,
    login_name: str = SECOND_WRITER,
    password: str = SECOND_WRITER_PASS,
    *,
    role_code: str = "keeper",
    display: str = "湿度争用员",
) -> dict:
    """在测试库内补一个与 keeper 同写权的第二账号，用于制造令牌争用败方。

    只靠种子里的 viewer 会在写鉴权层被 403，无法压到 humid:stub 令牌本身，
    所以这里直接落一个 keeper 角色账号再走真实 /api/login 拿令牌。
    """
    conn = sqlite3.connect(str(db_path()))
    try:
        exists = conn.execute(
            "SELECT id FROM staff_accounts WHERE login_name=?", (login_name,)
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO staff_accounts(login_name, pass_hash, display, role_code) "
                "VALUES (?,?,?,?)",
                (login_name, identity.hash_pass(password), display, role_code),
            )
            conn.commit()
    finally:
        conn.close()
    return login_headers(client, login_name, password)


def patch_humid(client, headers: dict, *, linked: bool, last_rh=None):
    return client.patch(
        "/api/stubs/humid",
        headers=headers,
        json={"linked": linked, "last_rh": last_rh},
    )


def patch_optics(client, headers: dict, *, linked: bool, last_brix=81.5):
    return client.patch(
        "/api/stubs/optics",
        headers=headers,
        json={"linked": linked, "last_brix": last_brix},
    )


def prepare_sealed_fill(
    client,
    headers: dict,
    *,
    session_code: str = "EX-F07",
    fill_code: str = "F-F07",
    drum_id: int = 1,
    kg_filled: float = 30.0,
    colony_id: int = 2,
    super_id: int = 3,
    humid_linked: bool = True,
    humid_rh: float | None = 55.0,
    optics_linked: bool = True,
    brix: float = 81.5,
) -> dict:
    """走真实 HTTP 主链造出一个已封存桶批。

    开场闸要求湿度计通码为真绿，所以链上准备阶段先接通空桩；
    事故/争用场景由调用方在采样前再把湿度空桩断开或并发施压。
    """
    if humid_linked:
        r = patch_humid(client, headers, linked=True, last_rh=humid_rh)
        assert r.status_code == 200, r.text
    if optics_linked:
        r = patch_optics(client, headers, linked=True, last_brix=brix)
        assert r.status_code == 200, r.text

    r = client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_code": session_code,
            "colony_id": colony_id,
            "super_ids": [super_id],
            "note": "hp_f07 夹具链",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]

    r = client.post(f"/api/sessions/{session_id}/close", headers=headers)
    assert r.status_code == 200, r.text

    r = client.post(
        "/api/fills",
        headers=headers,
        json={
            "fill_code": fill_code,
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": kg_filled,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    fill_id = r.json()["id"]

    r = client.post(f"/api/fills/{fill_id}/seal", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["sealed"] == 1, r.text
    return {
        "session_id": session_id,
        "fill_id": fill_id,
        "drum_id": drum_id,
        "session_code": session_code,
        "fill_code": fill_code,
    }


def post_sample(client, headers: dict, fill_id: int, *, moisture=17.6, brix=81.2,
                timeout: float | None = None):
    kwargs = {}
    if timeout is not None:
        kwargs["timeout"] = timeout
    return client.post(
        "/api/samples",
        headers=headers,
        json={"fill_id": fill_id, "moisture_pct": moisture, "brix": brix},
        **kwargs,
    )


def list_samples_api(client, headers: dict, fill_id: int | None = None) -> list[dict]:
    r = client.get(
        "/api/samples", headers=headers, params={"fill_id": fill_id} if fill_id else None
    )
    assert r.status_code == 200, r.text
    return r.json()


def sample_rows_db(fill_id: int | None = None) -> list[dict]:
    """直连测试库核对正式湿度区（nectar_samples）真实行数。"""
    conn = store.open_db(db_path())
    try:
        if fill_id is None:
            return store.fetchall(conn, "SELECT * FROM nectar_samples ORDER BY id")
        return store.fetchall(
            conn,
            "SELECT * FROM nectar_samples WHERE fill_id=? ORDER BY seq",
            (fill_id,),
        )
    finally:
        conn.close()


def journal_verbs(client, headers: dict, limit: int = 200) -> list[dict]:
    r = client.get("/api/journal", headers=headers, params={"limit": limit})
    assert r.status_code == 200, r.text
    return r.json()


def humid_traces(client, headers: dict, lock_name: str = HUMID_LOCK) -> list[dict]:
    r = client.get("/api/mutex", headers=headers)
    assert r.status_code == 200, r.text
    return [t for t in r.json().get("traces", []) if t.get("lock_name") == lock_name]
