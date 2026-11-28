"""Faza 5: najwyżej MAX_PARALLEL równoczesnych zapytań do Vulcana na klienta.

Prawdziwe połączenia do lokalnego serwera (MockTransport omija pulę połączeń
httpx, więc limit trzeba sprawdzić na sieci). Bez /data i bez vultron.py.
"""
import asyncio

import httpx
import pytest
from aiohttp import web

import edu_api

N_REQUESTS = 20


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    # Klient czyta proxy ze zmiennych środowiskowych (trust_env); lokalny serwer omijamy.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


async def _max_parallel(make_client) -> int:
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return web.json_response([])

    app = web.Application()
    app.router.add_get("/api/x", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        async with make_client() as client:
            results = await asyncio.gather(*[client.get(f"http://127.0.0.1:{port}/api/x")
                                             for _ in range(N_REQUESTS)])
        assert all(r.status_code == 200 for r in results)
    finally:
        await runner.cleanup()
    return peak


def test_vulcan_client_limits_parallel_requests():
    peak = asyncio.run(_max_parallel(lambda: edu_api.vulcan_client({})))
    assert 1 < peak <= edu_api.MAX_PARALLEL


def test_plain_client_is_not_limited():
    # Kontrola: test faktycznie widzi równoległość (bez limitu wszystkie naraz).
    assert asyncio.run(_max_parallel(httpx.AsyncClient)) > edu_api.MAX_PARALLEL


def test_queue_wait_has_no_pool_timeout():
    # Kolejka na wolne połączenie nie może kończyć się PoolTimeout przy ~40 zapytaniach.
    client = edu_api.vulcan_client({})
    try:
        assert client.timeout.pool is None
        assert client.timeout.read == 20
    finally:
        asyncio.run(client.aclose())
