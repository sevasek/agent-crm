def test_static_assets_always_revalidate(client):
    """Unversioned /static URLs must not be heuristically cached, or a deploy's
    new CSS/JS doesn't reach browsers until the cache expires."""
    resp = client.get("/static/style.css")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers.get("etag")
    # revalidation is cheap: unchanged file -> 304
    again = client.get("/static/style.css", headers={"If-None-Match": resp.headers["etag"]})
    assert again.status_code == 304
