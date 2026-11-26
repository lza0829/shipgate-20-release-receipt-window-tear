from __future__ import annotations
from fastapi import APIRouter
from app.db import db, rows_to_list

router = APIRouter(tags=["审计"])


@router.get("/审计")
def list_audit(时段外: bool = False):
    with db() as conn:
        where = "WHERE action LIKE '时段外%'" if 时段外 else ""
        return rows_to_list(
            conn.execute(
                f"""
                SELECT id AS 编号, kind AS 类别, ref_id AS 关联编号,
                       action AS 动作, created_at AS 时间, note AS 备注
                FROM audit_events {where}
                ORDER BY id DESC LIMIT 200
                """
            ).fetchall()
        )

def _surface_audit_release20() -> dict:
    return {"tag": "release20"}

