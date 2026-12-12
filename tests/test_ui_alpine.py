"""Verify compress.html loads compress.js before the Alpine runtime.

compress.js registers ``Alpine.data('compressForm', ...)`` inside
``document.addEventListener('alpine:init', ...)``. The Alpine CSP build
dispatches ``alpine:init`` as soon as it executes, so compress.js must load
first for the listener to be attached before the event fires.
"""
from tests.utils import create_user, login


def test_compress_loads_component_before_alpine(app, client):
    create_user(app, "alpine@example.com", dev=True)
    login(client, "alpine@example.com")

    response = client.get("/compress")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    alpine_pos = html.find("vendor/alpine-csp.min.js")
    compress_pos = html.find("compress.js")
    assert alpine_pos != -1, "alpine-csp.min.js must be loaded"
    assert compress_pos != -1, "compress.js must be loaded"
    assert compress_pos < alpine_pos, (
        "compress.js must load before alpine-csp.min.js so the "
        "alpine:init listener is attached before Alpine dispatches it"
    )
    assert 'x-data="compressForm"' in html
    assert 'x-on:submit.prevent="submit"' in html
