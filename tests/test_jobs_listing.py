from app.db import get_db
from app.jobs import create_job, query_jobs
from tests.utils import create_user, login


def test_jobs_page_requires_login(client):
    resp = client.get("/jobs")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_jobs_pagination_search_filter_sort_and_idor(app, client):
    user_a = create_user(app, "jobs-a@example.com")
    user_b = create_user(app, "jobs-b@example.com")

    with app.app_context():
        db = get_db()
        created_ids = []
        for i in range(12):
            kind = "tts" if i % 2 == 0 else "compress"
            source = "api" if i < 4 else "web"
            text = f"needle_{i}" if i == 3 else f"sample {i}"
            jid = create_job(user_a, kind, {"text": text}, source=source)
            # Distinct timestamps for deterministic created_at sorting
            ts = f"2026-01-01T00:00:{i:02d}+00:00"
            status = "completed" if i % 3 == 0 else "queued"
            db.execute(
                "UPDATE jobs SET created_at = ?, updated_at = ?, status = ? WHERE id = ?",
                (ts, ts, status, jid),
            )
            created_ids.append(jid)

        # Other user's job must never show up for user_a
        other_jid = create_job(user_b, "tts", {"text": "needle_other"}, source="api")
        db.commit()

        # 1. Pagination
        p1 = query_jobs(user_a, page=1, per_page=5)
        p2 = query_jobs(user_a, page=2, per_page=5)
        p3 = query_jobs(user_a, page=3, per_page=5)
        assert p1["total"] == 12
        assert p1["total_pages"] == 3
        assert len(p1["items"]) == 5
        assert p1["has_prev"] is False and p1["has_next"] is True
        assert len(p2["items"]) == 5
        assert p2["has_prev"] is True and p2["has_next"] is True
        assert len(p3["items"]) == 2
        assert p3["has_prev"] is True and p3["has_next"] is False

        # Clamping out-of-range page
        p_clamp = query_jobs(user_a, page=999, per_page=5)
        assert p_clamp["page"] == 3

        # 2. Search (including literal underscore escaping)
        s_res = query_jobs(user_a, q="needle_3")
        assert s_res["total"] == 1
        assert s_res["items"][0]["id"] == created_ids[3]

        # Wildcard '%' should not match all rows
        wild_res = query_jobs(user_a, q="%")
        assert wild_res["total"] == 0

        # 3. Filters (kind + source + status)
        f_res = query_jobs(user_a, kind="compress", source="api", status="completed")
        # i=1 (compress, api, queued), i=3 (compress, api, completed)
        assert f_res["total"] == 1
        assert f_res["items"][0]["id"] == created_ids[3]

        # 4. Sorting + SQL injection safety
        asc_res = query_jobs(user_a, sort="created_at", order="asc", per_page=12)
        assert asc_res["items"][0]["id"] == created_ids[0]
        assert asc_res["items"][-1]["id"] == created_ids[11]

        bad_sort = query_jobs(user_a, sort="created_at; DROP TABLE jobs;--", order="invalid")
        assert bad_sort["sort"] == "created_at"
        assert bad_sort["order"] == "desc"

    # 5. Web UI /jobs route renders properly and enforces IDOR isolation
    login(client, "jobs-a@example.com")
    resp = client.get("/jobs?per_page=5&page=2&sort=created_at&order=asc")
    assert resp.status_code == 200
    assert b"Page 2 of 3" in resp.data
    assert other_jid[:12].encode() not in resp.data

    resp_search = client.get("/jobs?q=needle_3")
    assert resp_search.status_code == 200
    assert created_ids[3][:12].encode() in resp_search.data
    assert b"1 job matching" in resp_search.data
