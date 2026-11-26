"""放行维护时段闸夹具（告警臂：时段外放行 + 可核留痕，整站唯一规则）。

覆盖：
1. 时段关闭点放行：允许落产，但时段册/发版单/名册/实例/总览/对账/审计同刷且一致
2. 时段开放点放行：普通时段内放行不带时段外标记
3. 双人同点：并发放行不得双切产版本（状态重读 + 部分唯一索引双保险）
4. 半截回滚：名册写后实例写失败，整笔回到操作前，无半截态
5. 读侧预判按写侧规则回放，不是红色提示条
6. 旧库迁移幂等且硬拒开关被清除
7. 入闸回执与库态同命运：假放行表面拆除后，回执/详情/总览/审计同一事实
8. 假账残留（surface_*）被迁移清除，总览放行桶只认真库态
9. 回执重放：放行响应的每个断言都能由放行事件/窗证/对账独立复到
10. 关窗旁路与放行写口并发交错：必分先后，窗灯事件桶三件套同命运
11. 在途状态窗证无差额：任何投影不得冒充已放行
12. 审计时序：申请→回执→入闸→放行，因果序不乱
"""
from __future__ import annotations

import os
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    monkeypatch.setenv("SHIPGATE_DB", tmp.name)
    # 确保拿到的是绑定本临时库的全新 app
    import importlib
    import app.config
    import app.db
    importlib.reload(app.config)
    importlib.reload(app.db)
    import app.seed
    importlib.reload(app.seed)
    app.seed.seed_if_empty()
    import app.main
    importlib.reload(app.main)
    with TestClient(app.main.app) as c:
        yield c
    os.unlink(tmp.name)


def _seed_release_id(client) -> int:
    return client.get("/api/发版单").json()[0]["编号"]


def _toggle_window(client, env: str, status: str):
    return client.post("/api/放行窗/切换", json={"环境": env, "状态": status})


def _promote(client, rid: int, env: str):
    return client.post(f"/api/发版单/{rid}/晋升", json={"目标环境": env})


def _release_snapshot(client, rid: int):
    """把同一事实在各读侧的投影一次取齐，供一致性断言。"""
    release = client.get(f"/api/发版单/{rid}").json()
    overview = client.get("/api/总览").json()
    reconcile = client.get("/api/对账").json()
    audit_rows = client.get("/api/审计").json()
    instances = client.get("/api/实例").json()
    return release, overview, reconcile, audit_rows, instances


# ---------- 夹具1：时段关闭点放行（告警臂）----------
def test_closed_window_promotion_succeeds_and_is_traced_everywhere(client):
    rid = _seed_release_id(client)
    # 先进到预（窗开）
    assert _promote(client, rid, "预").status_code == 200
    # 关掉产环境放行窗
    _toggle_window(client, "产", "窗关")

    # 读侧预判：窗关、时段外、仍可放行——与写口同一规则
    preview = client.get(f"/api/发版单/{rid}/放行预判", params={"目标环境": "产"}).json()
    assert preview["可放行"] is True
    assert preview["窗口状态"] == "窗关"
    assert preview["时段外"] is True

    resp = _promote(client, rid, "产")
    assert resp.status_code == 200
    body = resp.json()
    assert body["时段外"] is True
    assert "时段外" in body["回执"]

    release, overview, reconcile, audit_rows, instances = _release_snapshot(client, rid)

    # 发版单：已放行且带时段外事实
    assert release["状态"] == "已放行"
    assert release["时段外"] == 1

    # 总览：已放行计入时段外分桶，不进时段内桶
    dist = overview["分布"]
    assert dist["已放行"] == 1
    assert dist["已放行-时段外"] == 1
    assert dist["已放行-时段内"] == 0

    # 名册（环境版本）与实例：产版本已切、已挂，且双双带时段外标志
    prod_version = next(
        v for v in overview["环境版本"]
        if v["环境"] == "产" and v["应用"] == release["应用"]
    )
    assert prod_version["版本"] == release["目标版本"]
    assert prod_version["时段外"] == 1
    prod_instance = next(
        i for i in instances
        if i["环境"] == "产" and i["应用"] == release["应用"]
        and i["版本"] == release["目标版本"]
    )
    assert prod_instance["发版单编号"] == rid
    assert prod_instance["时段外"] == 1

    # 对账：时段外分桶 + 晋升事件窗态
    assert reconcile["发版统计"]["时段外放行"] == 1
    assert reconcile["发版统计"]["时段内放行"] == 0
    assert reconcile["晋升时段外"] == 1
    ledger = next(
        x for x in reconcile["名册与实例"]
        if x["环境"] == "产" and x["应用"] == release["应用"]
    )
    assert ledger["名册时段外"] == 1
    assert "1" in str(ledger["实例时段外们"])

    # 审计：可过滤出时段外放行事实，且窗态写在动作里
    filtered = client.get("/api/审计", params={"时段外": True}).json()
    assert any(a["关联编号"] == rid and "时段外" in a["动作"] for a in filtered)
    assert any(a["关联编号"] == rid and a["动作"] == "时段外放行到产" for a in audit_rows)


# ---------- 夹具2：时段开放点放行 ----------
def test_open_window_promotion_is_not_marked_out_of_window(client):
    rid = _seed_release_id(client)
    resp = _promote(client, rid, "预")
    assert resp.status_code == 200
    assert resp.json()["时段外"] is False
    assert resp.json()["窗口状态"] == "窗开"

    release = client.get(f"/api/发版单/{rid}").json()
    assert release["状态"] == "晋升中"
    assert release["时段外"] == 0

    overview = client.get("/api/总览").json()
    assert overview["分布"]["已放行-时段外"] == 0
    row = next(
        v for v in overview["环境版本"]
        if v["环境"] == "预" and v["应用"] == release["应用"]
    )
    assert row["时段外"] == 0

    reconcile = client.get("/api/对账").json()
    assert reconcile["晋升时段内"] == 1
    assert reconcile["晋升时段外"] == 0
    assert client.get("/api/审计", params={"时段外": True}).json() == []


# ---------- 夹具3：双人同点，不得双切 ----------
def test_concurrent_promotion_cannot_double_switch(client):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")
    _toggle_window(client, "产", "窗关")  # 顺带压并发下的时段外路径

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _promote(client, rid, "产"), range(2)))

    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 400], statuses
    success = next(r for r in results if r.status_code == 200).json()
    assert success["时段外"] is True

    # 产版本只切一次：只有一笔放产事件，名册/实例各一行目标版本
    reconcile = client.get("/api/对账").json()
    assert reconcile["晋升事件数"] == 2  # 预一笔 + 产一笔，产绝不重复
    release = client.get(f"/api/发版单/{rid}").json()
    assert release["状态"] == "已放行"
    instances = [
        i for i in client.get("/api/实例").json()
        if i["环境"] == "产" and i["应用"] == release["应用"]
        and i["版本"] == release["目标版本"]
    ]
    assert len(instances) == 1


# ---------- 夹具4：半截回滚（名册已切实例未挂）----------
def test_instance_failure_rolls_back_roster_and_release(client, monkeypatch):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")
    _toggle_window(client, "产", "窗关")

    # 记录操作前产名册版本
    before = client.get("/api/总览").json()
    app_name = client.get(f"/api/发版单/{rid}").json()["应用"]
    prod_before = next(
        v for v in before["环境版本"] if v["环境"] == "产" and v["应用"] == app_name
    )["版本"]

    # 让实例挂接在名册写入之后抛错
    import app.routers.promote as promote_mod

    def boom(*args, **kwargs):
        raise RuntimeError("实例挂接故障")

    monkeypatch.setattr(promote_mod, "upsert_instance", boom)

    with pytest.raises(RuntimeError):
        _promote(client, rid, "产")

    # 整笔回到操作前：发版单未放行、名册未切、无放产事件、无残留实例
    release = client.get(f"/api/发版单/{rid}").json()
    assert release["状态"] == "晋升中"
    assert release["当前环境"] == "预"
    assert release["时段外"] == 0
    after = client.get("/api/总览").json()
    prod_after = next(
        v for v in after["环境版本"] if v["环境"] == "产" and v["应用"] == app_name
    )["版本"]
    assert prod_after == prod_before
    reconcile = client.get("/api/对账").json()
    assert reconcile["晋升事件数"] == 1  # 只有预那笔，产那笔随事务回滚
    assert reconcile["发版统计"]["时段外放行"] == 0
    assert not any(
        a["关联编号"] == rid and "产" in a["动作"]
        for a in client.get("/api/审计").json()
    )

    # 恢复后同一张单仍可正常时段外落产
    monkeypatch.undo()
    ok = _promote(client, rid, "产")
    assert ok.status_code == 200 and ok.json()["时段外"] is True


# ---------- 夹具5：硬拒分支已不存在，全站只剩告警臂 ----------
def test_hard_reject_arm_removed_single_rule(client):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")
    _toggle_window(client, "产", "窗关")
    # 即使有人手工塞回旧硬拒开关，写口也不读它：判定路径只有告警臂一条
    client.post("/api/设置", json={"键": "维护窗硬拒", "值": "是"})
    resp = _promote(client, rid, "产")
    assert resp.status_code == 200
    assert resp.json()["时段外"] is True
    release = client.get(f"/api/发版单/{rid}").json()
    assert release["状态"] == "已放行"
    # 下一次迁移会把残留旧键清掉，整站不留双轨
    from app import db as db_mod
    with db_mod.db() as conn:
        db_mod.run_migrations(conn)
        assert conn.execute(
            "SELECT 1 FROM settings WHERE key='维护窗硬拒'"
        ).fetchone() is None


# ---------- 夹具6：旧库迁移幂等，重复执行不报错 ----------
def test_migration_idempotent_and_cleans_legacy_flag(client):
    from app import db as db_mod
    # 造一个带旧硬拒开关的库状态
    client.post("/api/设置", json={"键": "维护窗硬拒", "值": "是"})
    with db_mod.db() as conn:
        db_mod.run_migrations(conn)
        db_mod.run_migrations(conn)  # 再跑一次不报错
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(releases)").fetchall()}
        assert "out_of_window" in cols
        legacy = conn.execute(
            "SELECT value FROM settings WHERE key='维护窗硬拒'"
        ).fetchone()
        assert legacy is None


def _fresh_release_ready(client, version: str = "2.0.0") -> int:
    """走真实链路造一张待入闸单：申请→流水线绿（种子的应用1已有在途单，用应用2）。"""
    r = client.post(
        "/api/发版单",
        json={"应用编号": 2, "目标版本": version, "制品摘要": f"sha256:{version}"},
    )
    assert r.status_code == 200, r.text
    rid = r.json()["编号"]
    assert client.post(f"/api/发版单/{rid}/流水线", json={"流水线": "绿"}).status_code == 200
    return rid


# ---------- 夹具7：入闸回执与库态同命运（假放行表面已拆除）----------
def test_admit_receipt_matches_committed_state(client):
    rid = _fresh_release_ready(client)
    resp = client.post(f"/api/发版单/{rid}/入闸", json={})
    assert resp.status_code == 200
    body = resp.json()
    # 回执即库态：状态为真，且不得夹带任何假成功表面字段
    assert body["状态"] == "已入闸"
    assert "surface_ok" not in body
    assert "回执" not in body

    # 详情/总览/审计同刷同一事实，缺一则为本夹具失败
    detail = client.get(f"/api/发版单/{rid}").json()
    assert detail["状态"] == "已入闸"
    overview = client.get("/api/总览").json()
    assert overview["分布"]["已入闸"] == 2  # 种子在途一张 + 本单
    assert any(
        a["关联编号"] == rid and a["动作"] == "入闸"
        for a in client.get("/api/审计").json()
    )
    # 假账键不得留在设置里
    keys = {s["键"] for s in client.get("/api/设置").json()}
    assert "surface_last" not in keys
    assert "surface_ok" not in keys


# ---------- 夹具8：假账残留被迁移清除，总览只认真库态 ----------
def test_legacy_surface_ledger_purged_by_migration(client):
    # 模拟事故期残留：假放行桶账键
    client.post("/api/设置", json={"键": "surface_last", "值": '{"ok": true, "counts": {"已放行": 9}}'})
    client.post("/api/设置", json={"键": "surface_ok", "值": "1"})
    from app import db as db_mod
    with db_mod.db() as conn:
        db_mod.run_migrations(conn)
    keys = {s["键"] for s in client.get("/api/设置").json()}
    assert "surface_last" not in keys
    assert "surface_ok" not in keys
    # 假账曾声称已放行=9，真库一张都没有：总览放行桶不得暗加
    overview = client.get("/api/总览").json()
    assert overview["分布"]["已放行"] == 0
    reconcile = client.get("/api/对账").json()
    assert reconcile["发版统计"]["已放行"] == 0


# ---------- 夹具9：回执重放——响应断言可由独立读侧逐一复到 ----------
def test_receipt_replays_against_independent_projections(client):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")
    _toggle_window(client, "产", "窗关")
    resp = _promote(client, rid, "产")
    assert resp.status_code == 200
    body = resp.json()
    assert body["时段外"] is True

    # 放行事件列表：独立第三投影，窗态与回执同记录
    events = [
        e for e in client.get("/api/放行事件").json()
        if e["发版单编号"] == rid
    ]
    assert len(events) == 2
    prod = next(e for e in events if e["到环境"] == "产")
    assert prod["决定"] == "放行"
    assert prod["时段外"] == 1

    # 窗证：窗灯/事件/对账桶/审计四投影同命运，差额为空
    ev = client.get(f"/api/发版单/{rid}/窗证").json()
    assert ev["一致"] is True
    assert ev["差额"] == []
    assert ev["对账放行桶"] == "时段外放行"
    assert ev["当前窗灯"]["产"] == "窗关"
    assert ev["发版单"]["状态"] == "已放行"

    # 对账放行桶水位独立复检
    reconcile = client.get("/api/对账").json()
    assert reconcile["发版统计"]["时段外放行"] == 1
    assert reconcile["晋升时段外"] == 1


# ---------- 夹具10：关窗旁路与放行写口并发交错，三件套同命运 ----------
def test_close_window_and_promote_interleave_consistently(client):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")

    # 关窗写口与放行写口并发：同一把排他锁，必分先后，不允许半截拧花
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda fn: fn(),
            [lambda: _toggle_window(client, "产", "窗关"), lambda: _promote(client, rid, "产")],
        ))
    assert all(r.status_code == 200 for r in results)

    # 无论谁先谁后：事件窗态、发版单时段外、对账分桶、窗证必须同命运
    release = client.get(f"/api/发版单/{rid}").json()
    assert release["状态"] == "已放行"
    prod = next(
        e for e in client.get("/api/放行事件").json()
        if e["发版单编号"] == rid and e["到环境"] == "产"
    )
    assert bool(prod["时段外"]) == bool(release["时段外"])
    reconcile = client.get("/api/对账").json()
    if release["时段外"]:
        assert reconcile["发版统计"]["时段外放行"] == 1
        assert reconcile["发版统计"]["时段内放行"] == 0
    else:
        assert reconcile["发版统计"]["时段外放行"] == 0
        assert reconcile["发版统计"]["时段内放行"] == 1
    ev = client.get(f"/api/发版单/{rid}/窗证").json()
    assert ev["一致"] is True, ev["差额"]


# ---------- 夹具11：在途状态窗证无差额，任何投影不得冒充已放行 ----------
def test_window_evidence_clean_while_in_transit(client):
    rid = _seed_release_id(client)
    _promote(client, rid, "预")
    ev = client.get(f"/api/发版单/{rid}/窗证").json()
    assert ev["一致"] is True
    assert ev["差额"] == []
    assert ev["对账放行桶"] is None
    assert all(e["到环境"] != "产" for e in ev["放行事件"])
    # 总览与对账的放行桶同样不得暗加
    assert client.get("/api/总览").json()["分布"]["已放行"] == 0
    assert client.get("/api/对账").json()["发版统计"]["已放行"] == 0


# ---------- 夹具12：审计时序——申请→回执→入闸→放行，因果序不乱 ----------
def test_audit_trail_follows_causal_order(client):
    rid = _fresh_release_ready(client, "2.1.0")
    assert client.post(f"/api/发版单/{rid}/入闸", json={}).status_code == 200
    _promote(client, rid, "预")
    _toggle_window(client, "产", "窗关")
    _promote(client, rid, "产")
    ev = client.get(f"/api/发版单/{rid}/窗证").json()
    assert ev["一致"] is True
    actions = [a["动作"] for a in ev["审计"]]
    assert actions == ["申请发版", "流水线回执", "入闸", "时段内放行到预", "时段外放行到产"]
