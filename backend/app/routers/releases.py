from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from app.db import db, rows_to_list, row_to_dict
from app.services.common import (
    RELEASE_SELECT,
    assert_app_enabled,
    audit,
    get_release,
    get_setting,
    next_serial,
    now_str,
)

router = APIRouter(tags=["发版单"])


class ReleaseIn(BaseModel):
    应用编号: int
    目标版本: str = Field(min_length=1)
    制品摘要: str = ""
    金丝雀比例: int | None = None
    备注: str = ""


class PipelineIn(BaseModel):
    流水线: str


@router.get("/发版单")
def list_releases():
    with db() as conn:
        return rows_to_list(conn.execute(RELEASE_SELECT + " ORDER BY r.id DESC").fetchall())


@router.get("/发版单/{release_id}")
def one_release(release_id: int):
    with db() as conn:
        return row_to_dict(get_release(conn, release_id))


# 已放行前的在途状态：这些状态下任何投影都不得冒充已放行
PRE_RELEASE_STATUSES = ("待入闸", "已入闸", "晋升中", "回滚中")


@router.get("/发版单/{release_id}/窗证")
def window_evidence(release_id: int):
    """窗证：同一笔放行在窗册开放灯/放行事件/对账放行桶/审计四个投影一次取齐对读。
    同命运校验：已放行必须由到产放行事件、对账放行桶、审计放行记录、名册与实例共同佐证，
    缺一即差额；在途状态下任何投影不得冒充已放行。差额为空即窗外证据与回执一致。"""
    with db() as conn:
        release = row_to_dict(get_release(conn, release_id))
        events = rows_to_list(
            conn.execute(
                """
                SELECT pe.id AS 编号, pe.decision AS 决定,
                       fe.code AS 从环境, te.code AS 到环境,
                       (1 - pe.in_window) AS 时段外, pe.created_at AS 时间, pe.note AS 备注
                FROM promote_events pe
                LEFT JOIN environments fe ON fe.id = pe.from_env_id
                JOIN environments te ON te.id = pe.to_env_id
                WHERE pe.release_id=? ORDER BY pe.id
                """,
                (release_id,),
            ).fetchall()
        )
        # 当前窗灯：该单当前环境 + 落到过的目标环境，灯态与窗册页同一张表
        env_codes = {e["到环境"] for e in events if e["到环境"]}
        if release["当前环境"]:
            env_codes.add(release["当前环境"])
        lights = {}
        for code in sorted(env_codes):
            w = conn.execute(
                """
                SELECT w.status FROM release_windows w
                JOIN environments e ON e.id = w.env_id
                WHERE e.code=? ORDER BY w.id DESC LIMIT 1
                """,
                (code,),
            ).fetchone()
            lights[code] = w["status"] if w else "无窗"
        audits = rows_to_list(
            conn.execute(
                """
                SELECT id AS 编号, kind AS 类别, action AS 动作,
                       created_at AS 时间, note AS 备注
                FROM audit_events
                WHERE ref_id=? AND kind IN ('发版单','晋升','回滚')
                ORDER BY id
                """,
                (release_id,),
            ).fetchall()
        )
        released_events = [e for e in events if e["决定"] == "放行"]
        prod_events = [e for e in released_events if e["到环境"] == "产"]
        prod_release_audits = [
            a for a in audits if a["类别"] == "晋升" and "放行到产" in a["动作"]
        ]
        # 对账放行桶归属：与对账页/总览同一口径（status + out_of_window 直推）
        bucket = None
        if release["状态"] == "已放行":
            bucket = "时段外放行" if release["时段外"] else "时段内放行"

        gaps = []
        if release["状态"] == "已放行":
            if not prod_events:
                gaps.append("状态已放行但缺到产放行事件")
            if not prod_release_audits:
                gaps.append("状态已放行但审计缺放行到产记录")
            if not release["放行时间"]:
                gaps.append("状态已放行但放行时间为空")
            prod = conn.execute(
                "SELECT id FROM environments WHERE code='产'"
            ).fetchone()
            roster = conn.execute(
                "SELECT version FROM app_env_versions WHERE app_id=? AND env_id=?",
                (release["应用编号"], prod["id"]),
            ).fetchone()
            if not roster or roster["version"] != release["目标版本"]:
                gaps.append("状态已放行但产名册未切到目标版本")
            inst = conn.execute(
                "SELECT 1 FROM instances WHERE release_id=? AND env_id=? AND version=?",
                (release_id, prod["id"], release["目标版本"]),
            ).fetchone()
            if not inst:
                gaps.append("状态已放行但产环境无该单实例")
        elif release["状态"] in PRE_RELEASE_STATUSES:
            if prod_events:
                gaps.append("在途状态却存在到产放行事件")
            if prod_release_audits:
                gaps.append("在途状态但审计已记放行到产")
        # 时段外标志同命运：在途或已放行时，最近一次放行的窗态必须与发版单时段外一致
        if release["状态"] in ("晋升中", "已放行") and released_events:
            if bool(released_events[-1]["时段外"]) != bool(release["时段外"]):
                gaps.append("放行事件窗态与发版单时段外标志不一致")
        return {
            "发版单": release,
            "放行事件": events,
            "当前窗灯": lights,
            "对账放行桶": bucket,
            "审计": audits,
            "差额": gaps,
            "一致": not gaps,
        }


@router.post("/发版单")
def create_release(body: ReleaseIn):
    # 排他写事务：单号发放在锁内重读，并发申请不会撞号
    with db(write=True) as conn:
        assert_app_enabled(conn, body.应用编号)
        ratio = body.金丝雀比例
        if ratio is None:
            ratio = int(get_setting(conn, "金丝雀默认比例", "10") or "10")
        if ratio < 0 or ratio > 100:
            raise HTTPException(400, "金丝雀比例须在 0 到 100")
        serial = next_serial(conn)
        now = now_str()
        cur = conn.execute(
            """
            INSERT INTO releases(
              serial, app_id, target_version, artifact_digest, status, pipeline_status,
              canary_ratio, note, created_at
            ) VALUES (?, ?, ?, ?, '待入闸', '未回执', ?, ?, ?)
            """,
            (serial, body.应用编号, body.目标版本, body.制品摘要, ratio, body.备注, now),
        )
        rid = cur.lastrowid
        audit(conn, "发版单", rid, "申请发版", serial)
        return row_to_dict(get_release(conn, rid))


@router.post("/发版单/{release_id}/入闸")
def admit(release_id: int):
    # 排他写事务：入闸判定与写入同锁，回执只反映已提交的真库态
    with db(write=True) as conn:
        r = conn.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()
        if not r:
            raise HTTPException(404, "发版单不存在")
        if r["status"] != "待入闸":
            raise HTTPException(400, "仅待入闸可入闸")
        assert_app_enabled(conn, r["app_id"])
        must_green = get_setting(conn, "入闸须流水线绿", "是") == "是"
        if must_green and r["pipeline_status"] != "绿":
            raise HTTPException(400, "流水线未绿，禁止入闸")
        if not r["artifact_digest"]:
            raise HTTPException(400, "缺少制品摘要，禁止入闸")
        active = conn.execute(
            """
            SELECT id FROM releases
            WHERE app_id=? AND id!=? AND status IN ('已入闸','晋升中','已放行','回滚中')
            """,
            (r["app_id"], release_id),
        ).fetchone()
        if active:
            raise HTTPException(400, "同应用已有在途发版单，禁止并行入闸")
        test = conn.execute("SELECT id FROM environments WHERE code='测'").fetchone()
        now = now_str()
        conn.execute(
            """
            UPDATE releases SET status='已入闸', admitted_at=?, current_env_id=? WHERE id=?
            """,
            (now, test["id"], release_id),
        )
        audit(conn, "发版单", release_id, "入闸", r["serial"])
        # 回执即库态：不再经过任何假成功表面，详情/总览/对账/审计同刷同一事实
        return row_to_dict(get_release(conn, release_id))


@router.post("/发版单/{release_id}/流水线")
def set_pipeline(release_id: int, body: PipelineIn):
    if body.流水线 not in ("未回执", "绿", "红"):
        raise HTTPException(400, "流水线状态非法")
    with db(write=True) as conn:
        r = conn.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()
        if not r:
            raise HTTPException(404, "发版单不存在")
        conn.execute(
            "UPDATE releases SET pipeline_status=? WHERE id=?",
            (body.流水线, release_id),
        )
        audit(conn, "发版单", release_id, "流水线回执", body.流水线)
        return row_to_dict(get_release(conn, release_id))
