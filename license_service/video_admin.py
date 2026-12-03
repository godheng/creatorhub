"""AI video operations under the existing authenticated admin session."""
from fastapi import Request
from pydantic import BaseModel, Field

from .video import Adjustment, Review


class CustomerInput(BaseModel):
    note: str = Field(default="", max_length=500)


class LicenseLink(BaseModel):
    license_id: str = Field(pattern=r"^[0-9a-f]{24}$")


def add_video_admin(app, video, auth):
    @app.get("/api/video/customers")
    def customers(request: Request):
        auth(request)
        with video.store.connect() as db:
            rows = db.execute("""
                SELECT c.id AS customer_id, c.note,
                       COALESCE(SUM(l.available_delta), 0) AS available,
                       COALESCE(SUM(l.frozen_delta), 0) AS frozen
                FROM video_customers c
                LEFT JOIN video_ledger l ON l.customer_id = c.id
                GROUP BY c.id, c.note, c.created
                ORDER BY c.created DESC, c.id DESC
            """)
            return [dict(row) for row in rows]

    @app.post("/api/video/customers", status_code=201)
    def create(body: CustomerInput, request: Request):
        auth(request)
        return {"customer_id": video.create_customer(body.note.strip())}

    @app.get("/api/video/customers/{customer_id}")
    def customer(customer_id: str, request: Request):
        auth(request)
        with video.store.connect() as db:
            row = video.customer(db, customer_id)
            licenses = [r["license_id"] for r in db.execute(
                "SELECT license_id FROM video_license_customers WHERE customer_id=?", (customer_id,))]
            jobs = []
            for task in db.execute("SELECT * FROM video_jobs WHERE customer_id=? ORDER BY created DESC",
                                   (customer_id,)):
                usage = db.execute("SELECT usage_json FROM video_upstream_usage WHERE task_id=?",
                                   (task["id"],)).fetchone()
                jobs.append({**video.summary(db, task), "upstream_id": task["upstream_id"],
                             "upstream_status": task["upstream_status"], "upstream_key": task["upstream_key"],
                             "usage": usage["usage_json"] if usage else "", "review": task["review"]})
            return {"customer_id": customer_id, "note": row["note"], "licenses": licenses,
                    **video.balance(db, customer_id), "ledger": video.ledger(db, customer_id, admin=True),
                    "jobs": jobs}

    @app.post("/api/video/customers/{customer_id}/licenses")
    def link(customer_id: str, body: LicenseLink, request: Request):
        auth(request)
        video.link_license(customer_id, body.license_id)
        return {"ok": True}

    @app.post("/api/video/customers/{customer_id}/adjustments")
    def adjustment(customer_id: str, body: Adjustment, request: Request):
        auth(request)
        return video.adjustment(customer_id, body)

    @app.post("/api/video/customers/{customer_id}/jobs/{task_id}/review")
    def review(customer_id: str, task_id: str, body: Review, request: Request):
        auth(request)
        return video.review(customer_id, task_id, body)
