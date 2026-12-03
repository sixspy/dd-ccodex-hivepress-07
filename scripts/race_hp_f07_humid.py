#!/usr/bin/env python3
"""race_hp_f07_humid · hivepress-07 蜂箱湿度计空桩令牌并发压迫脚本。

题号 hivepress-07；能力主链：「湿度计空桩未通禁写正式湿度」（甲写法）。

做什么
------
1. 登录 keeper 与第二写账号 rh-racer（同写权，用于令牌争用的败方）。
2. 走真实 HTTP 主链造出已封存桶批（准备阶段接通湿度空桩以过开场闸）。
3. 确定性令牌败方：rh-racer 先持 ``humid:stub`` 令牌，keeper 写正式湿度
   必须 409 且零新增行，随后释放。
4. 压力主体：``--rounds`` 轮「并发双请求」（keeper / rh-racer 各一），
   外加一轮 24 齐发爆发；每个请求都计数，默认总调用数 > 110。
5. 核对不变量：正式湿度行数 == 200 胜方数；无 5xx；mutex 痕迹 won/lost 齐备。
6. 独核07/蜂核07：把蜂箱湿度计空桩断开（linked=0），再写正式湿度必须
   400 且点名「蜂箱湿度计空桩未接通」，该桶正式湿度保持零行；最后恢复接通。

用法
----
    python scripts/race_hp_f07_humid.py
    python scripts/race_hp_f07_humid.py --base-url http://127.0.0.1:13017 --rounds 64
    HIVEPRESS_DB=/path/to/server.db python scripts/race_hp_f07_humid.py --no-auto-start

仅依赖 Python 标准库（HTTP 用 urllib，并发用 threading）；若目标地址不通且
允许自动起服，会用当前解释器以 uvicorn 拉起一个隔离临时库的实例。
退出码 0 表示全部裁定通过。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HUMID_LOCK = "humid:stub"
KEEPER = ("keeper", "hive-demo")
RACER = ("rh-racer", "hive-demo")


class CallCounter:
    def __init__(self) -> None:
        self.n = 0
        self.lock = threading.Lock()

    def tick(self) -> None:
        with self.lock:
            self.n += 1


def http_call(method: str, url: str, *, token: str | None = None, body: dict | None = None,
              timeout: float = 20.0, counter: CallCounter | None = None):
    """发起一次 HTTP 调用并计数；返回 (status_code, json_or_text)。"""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    if counter is not None:
        counter.tick()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(text) if text else None
            except json.JSONDecodeError:
                return resp.status, {"detail": text}
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(text) if text else None
        except json.JSONDecodeError:
            return e.code, {"detail": text}
    except (urllib.error.URLError, OSError) as e:
        return 0, {"detail": f"连接失败: {e}"}


def wait_ready(base: str, counter: CallCounter, tries: int = 60) -> bool:
    for _ in range(tries):
        status, _ = http_call("GET", f"{base}/api/meta", counter=counter, timeout=3)
        if status == 200:
            return True
        time.sleep(0.5)
    return False


def resolve_db_path() -> Path:
    env = os.environ.get("HIVEPRESS_DB")
    return Path(env) if env else ROOT / "data" / "hivepress.db"


def ensure_racer_account(db_path: Path) -> None:
    """在服务所用库内补第二个 keeper 写权账号 rh-racer（与种子同口令）。"""
    from backend.identity import hash_pass  # 仅依赖标准库 + backend.store

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15)
    try:
        exists = conn.execute(
            "SELECT id FROM staff_accounts WHERE login_name=?", (RACER[0],)
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO staff_accounts(login_name, pass_hash, display, role_code) "
                "VALUES (?,?,?,?)",
                (RACER[0], hash_pass(RACER[1]), "湿度争用员", "keeper"),
            )
            conn.commit()
    finally:
        conn.close()


def _server_python() -> str:
    """自动起服时优先用当前解释器；若它没装 uvicorn，回落到仓库 .venv。"""
    try:
        import uvicorn  # noqa: F401

        return sys.executable
    except ImportError:
        venv_py = ROOT / ".venv" / "bin" / "python"
        if venv_py.exists():
            return str(venv_py)
        return sys.executable


def start_server(port: int, db_path: Path, log_path: Path):
    env = dict(os.environ)
    env["HIVEPRESS_DB"] = str(db_path)
    log_f = open(log_path, "wb")  # noqa: SIM115 - 进程生命周期内保留
    proc = subprocess.Popen(
        [_server_python(), "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    return proc, log_f


def login(base: str, counter: CallCounter, who: tuple[str, str]) -> str:
    status, data = http_call(
        "POST", f"{base}/api/login", body={"login_name": who[0], "password": who[1]},
        counter=counter,
    )
    assert status == 200, f"登录 {who[0]} 失败: {status} {data}"
    return data["token"]


def db_count_samples(db_path: Path, fill_id: int) -> int:
    conn = sqlite3.connect(str(db_path), timeout=15)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM nectar_samples WHERE fill_id=?", (fill_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="hivepress-07 湿度空桩令牌并发压迫")
    ap.add_argument("--base-url", default="http://127.0.0.1:13040")
    ap.add_argument("--rounds", type=int, default=64, help="并发双请求轮数（默认 64 -> 128 次采样）")
    ap.add_argument("--burst", type=int, default=24, help="同步爆发请求数（默认 24）")
    ap.add_argument("--no-auto-start", action="store_true", help="目标不通时不自动起服")
    args = ap.parse_args()

    counter = CallCounter()
    base = args.base_url.rstrip("/")
    port = int(base.split(":")[-1]) if ":" in base.split("//")[-1] else 13040
    ts = time.strftime("%Y%m%d%H%M%S")
    auto_proc = None
    log_f = None
    db_path = resolve_db_path()
    auto_db = None

    print("=" * 72)
    print("hivepress-07 · race_hp_f07_humid 蜂箱湿度计空桩令牌压迫")
    print(f"目标服务: {base}  轮数: {args.rounds}  爆发: {args.burst}")
    print("=" * 72)

    if not wait_ready(base, counter, tries=2):
        if args.no_auto_start:
            print(f"[FATAL] 服务不可达且指定 --no-auto-start：{base}")
            return 2
        auto_db = Path(tempfile.gettempdir()) / f"hp_f07_race_{os.getpid()}_{ts}.db"
        auto_log = Path(tempfile.gettempdir()) / f"hp_f07_race_{os.getpid()}_{ts}.log"
        print(f"[INFO] 目标不可达，自动起服（隔离库 {auto_db}）…")
        auto_proc, log_f = start_server(port, auto_db, auto_log)
        db_path = auto_db
        base = f"http://127.0.0.1:{port}"
        if not wait_ready(base, counter, tries=80):
            print(f"[FATAL] 自动起服失败，见日志 {auto_log}")
            if auto_proc:
                auto_proc.kill()
            return 2
        print(f"[INFO] 服务已就绪，日志 {auto_log}")

    failures: list[str] = []

    try:
        # 第二写账号落库（若打外部已起服务，写到该服务的 HIVEPRESS_DB）
        try:
            ensure_racer_account(db_path)
        except Exception as e:  # noqa: BLE001
            failures.append(f"第二写账号准备失败: {e}")

        token_a = login(base, counter, KEEPER)
        headers_a = {"Authorization": f"Bearer {token_a}"}
        token_b = login(base, counter, RACER)
        headers_b = {"Authorization": f"Bearer {token_b}"}
        print("[SETUP] 双写账号登录成功：keeper / rh-racer")

        # 接通两个空桩以通过开场闸/采样口径（湿度读数 55%RH 有效）
        s, d = http_call("PATCH", f"{base}/api/stubs/humid", token=token_a,
                         body={"linked": True, "last_rh": 55.0}, counter=counter)
        assert s == 200, f"接通湿度计失败: {s} {d}"
        s, d = http_call("PATCH", f"{base}/api/stubs/optics", token=token_a,
                         body={"linked": True, "last_brix": 81.5}, counter=counter)
        assert s == 200, f"接通折光仪失败: {s} {d}"

        # 专用蜜桶 + 场次 + 封桶（race 桶）
        drum_code = f"D-RACE-{ts}"
        s, d = http_call("POST", f"{base}/api/drums", token=token_a,
                         body={"drum_code": drum_code, "capacity_kg": 500.0}, counter=counter)
        assert s == 200, f"建桶失败: {s} {d}"
        drum_id = d["id"]

        session_code = f"EX-RACE-{ts}"
        s, d = http_call("POST", f"{base}/api/sessions", token=token_a,
                         body={"session_code": session_code, "colony_id": 2,
                               "super_ids": [3], "note": "hp_f07 race"}, counter=counter)
        assert s == 200, f"开场失败（湿度闸？）: {s} {d}"
        session_id = d["id"]
        http_call("POST", f"{base}/api/sessions/{session_id}/close", token=token_a, counter=counter)

        fill_code = f"F-RACE-{ts}"
        s, d = http_call("POST", f"{base}/api/fills", token=token_a,
                         body={"fill_code": fill_code, "session_id": session_id,
                               "drum_id": drum_id, "kg_filled": 40.0, "as_shadow": False},
                         counter=counter)
        assert s == 200, f"草稿桶批失败: {s} {d}"
        race_fill_id = d["id"]
        s, d = http_call("POST", f"{base}/api/fills/{race_fill_id}/seal", token=token_a, counter=counter)
        assert s == 200 and d.get("sealed") == 1, f"封桶失败: {s} {d}"

        # 红色（未通核）专用桶批，复用同一场次/桶
        red_code = f"F-RACE-RED-{ts}"
        s, d = http_call("POST", f"{base}/api/fills", token=token_a,
                         body={"fill_code": red_code, "session_id": session_id,
                               "drum_id": drum_id, "kg_filled": 20.0, "as_shadow": False},
                         counter=counter)
        assert s == 200, f"红相桶批草稿失败: {s} {d}"
        red_fill_id = d["id"]
        s, d = http_call("POST", f"{base}/api/fills/{red_fill_id}/seal", token=token_a, counter=counter)
        assert s == 200 and d.get("sealed") == 1, f"红相封桶失败: {s} {d}"
        print(f"[SETUP] 链就绪：drum={drum_id} session={session_id} "
              f"race_fill={race_fill_id} red_fill={red_fill_id}")

        def sample(headers: dict, fill_id: int, tag: str):
            return http_call(
                "POST", f"{base}/api/samples", token=headers["Authorization"].split(" ", 1)[1],
                body={"fill_id": fill_id,
                      "moisture_pct": round(17.4 + (hash(tag) % 50) / 100.0, 3),
                      "brix": 81.0},
                counter=counter, timeout=30,
            )

        # ── 阶段 0：确定性令牌败方 ──────────────────────────────────────────
        s, d = http_call("POST", f"{base}/api/mutex/acquire", token=token_b,
                         body={"lock_name": HUMID_LOCK}, counter=counter)
        assert s == 200, f"racer 持令牌失败: {s} {d}"
        s, d = sample(headers_a, race_fill_id, "deterministic-loser")
        det_status = s
        http_call("POST", f"{base}/api/mutex/release", token=token_b,
                  body={"lock_name": HUMID_LOCK}, counter=counter)
        print(f"[PHASE0] 持令牌时 keeper 写口 -> HTTP {det_status} ({d.get('detail') if isinstance(d, dict) else d})")
        if det_status != 409:
            failures.append(f"确定性令牌败方应 409，实际 {det_status}")
        if db_count_samples(db_path, race_fill_id) != 0:
            failures.append("确定性败方竟新增了正式湿度行")

        # ── 阶段 1：64 轮并发双请求 ───────────────────────────────────────
        pair_statuses: list[int] = []
        pair_lock = threading.Lock()

        def one_pair(rnd: int):
            barrier = threading.Barrier(2)

            def fire(headers, tag):
                barrier.wait()
                st, _ = sample(headers, race_fill_id, f"pair-{rnd}-{tag}")
                with pair_lock:
                    pair_statuses.append(st)

            with ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(fire, headers_a, "a")
                f2 = ex.submit(fire, headers_b, "b")
                f1.result()
                f2.result()

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(one_pair, range(args.rounds)))
        pair_ms = (time.perf_counter() - t0) * 1000
        print(f"[PHASE1] {args.rounds} 轮双发完成，耗时 {pair_ms:.0f}ms，状态分布 {dict(_counts(pair_statuses))}")

        # ── 阶段 2：24 同步齐发爆发 ────────────────────────────────────────
        burst_n = max(2, args.burst)
        burst_barrier = threading.Barrier(burst_n)
        burst_statuses: list[int] = []
        burst_lock = threading.Lock()

        def burst_fire(i: int):
            burst_barrier.wait()
            headers = headers_a if i % 2 == 0 else headers_b
            st, _ = sample(headers, race_fill_id, f"burst-{i}")
            with burst_lock:
                burst_statuses.append(st)

        with ThreadPoolExecutor(max_workers=burst_n) as pool:
            list(pool.map(burst_fire, range(burst_n)))
        print(f"[PHASE2] {burst_n} 齐发爆发，状态分布 {dict(_counts(burst_statuses))}")

        race_statuses = pair_statuses + burst_statuses
        race_counts = _counts(race_statuses)
        winners = race_counts.get(200, 0)
        losers_409 = race_counts.get(409, 0)
        server_5xx = sum(v for k, v in race_counts.items() if k >= 500)

        # ── 核验正式湿度行数 == 胜方数（API + 直连库）─────────────────────
        s, rows = http_call("GET", f"{base}/api/samples", token=token_a,
                            counter=counter)
        api_rows = [r for r in rows if r["fill_id"] == race_fill_id]
        db_rows = db_count_samples(db_path, race_fill_id)
        print(f"[CHECK] 竞速桶正式湿度行：API={len(api_rows)} DB={db_rows}  200胜方={winners} "
              f"409败方={losers_409} 5xx={server_5xx}")
        if server_5xx:
            failures.append(f"竞速阶段出现 {server_5xx} 个 5xx")
        if len(api_rows) != winners or db_rows != winners:
            failures.append(f"正式湿度行数({len(api_rows)}/{db_rows}) != 胜方数({winners})，败方可能落行")
        if losers_409 == 0 and det_status != 409:
            failures.append("整轮压迫未压出任何令牌败方")

        # 令牌痕迹分册
        s, mx = http_call("GET", f"{base}/api/mutex", token=token_a, counter=counter)
        traces = [t for t in (mx or {}).get("traces", []) if t.get("lock_name") == HUMID_LOCK]
        tr_won = sum(1 for t in traces if t["outcome"] == "won")
        tr_lost = sum(1 for t in traces if t["outcome"] == "lost")
        print(f"[CHECK] humid:stub 痕迹：won={tr_won} lost={tr_lost}（最近 {len(traces)} 条在册）")
        if tr_lost == 0:
            failures.append("mutex_traces 缺少 humid:stub lost 痕迹")

        # ── 阶段 3：独核07 / 蜂核07 —— 未通正式湿度保持不变 ───────────────
        print("[PHASE3] 独核07/蜂核07：断开蜂箱湿度计空桩 …")
        s, d = http_call("PATCH", f"{base}/api/stubs/humid", token=token_a,
                         body={"linked": False, "last_rh": 55.0}, counter=counter)
        assert s == 200, f"断开湿度计失败: {s} {d}"
        s, humid = http_call("GET", f"{base}/api/stubs/humid", token=token_a, counter=counter)
        print(f"[RED] 通码状态 linked={humid.get('linked')} gate={humid.get('gate_code')} "
              f"green={humid.get('green')} backfill_allowed={humid.get('backfill_allowed')}")
        if humid.get("linked") != 0 or humid.get("green") is not False:
            failures.append("未通时桥裁定仍报绿（湿度通码假绿未堵住）")

        red_before_db = db_count_samples(db_path, red_fill_id)
        red_results = []
        for i in range(3):
            st, d = sample(headers_a, red_fill_id, f"red-{i}")
            red_results.append((st, d.get("detail") if isinstance(d, dict) else str(d)))
        red_after_db = db_count_samples(db_path, red_fill_id)
        s, journal = http_call("GET", f"{base}/api/journal?limit=200", token=token_a, counter=counter)
        blocked_events = [j for j in journal if j.get("verb") == "humid.gate_blocked"]
        print(f"[RED] 未通写结果: {red_results}")
        print(f"[RED] 红桶正式湿度行 DB：before={red_before_db} after={red_after_db}；"
              f"humid.gate_blocked 审计={len(blocked_events)} 条")
        for st, detail in red_results:
            if st != 400 or "蜂箱湿度计空桩未接通" not in (detail or ""):
                failures.append(f"未通写应 400 且点名蜂箱湿度计空桩，实际 {st} {detail}")
        if red_before_db != 0 or red_after_db != 0:
            failures.append("蜂箱湿度计空桩未通，正式湿度行发生新增")
        if not blocked_events:
            failures.append("审计缺少 humid.gate_blocked 留痕")

        # 恢复接通，便于后续五页巡检看到真绿
        http_call("PATCH", f"{base}/api/stubs/humid", token=token_a,
                  body={"linked": True, "last_rh": 55.0}, counter=counter)
        print("[RED] 已恢复湿度计接通（linked=true, rh=55）")

    except AssertionError as e:
        failures.append(f"准备/流程断言失败: {e}")
    except Exception as e:  # noqa: BLE001
        failures.append(f"脚本异常: {type(e).__name__}: {e}")
    finally:
        if auto_proc is not None:
            auto_proc.terminate()
            try:
                auto_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                auto_proc.kill()
            if log_f is not None:
                log_f.close()

    print("=" * 72)
    print(f"CALLS_TOTAL = {counter.n}  （压迫目标 > 110：{'达标' if counter.n > 110 else '未达标'}）")
    if counter.n <= 110:
        failures.append(f"调用次数 {counter.n} 未超过 110")
    if failures:
        print("VERDICT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("VERDICT: PASS —— 湿度空桩未通禁写正式湿度；令牌败方零新增；调用压迫达标。")
    return 0


def _counts(statuses: list[int]) -> dict[int, int]:
    out: dict[int, int] = {}
    for s in statuses:
        out[s] = out.get(s, 0) + 1
    return out


if __name__ == "__main__":
    raise SystemExit(main())
