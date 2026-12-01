import asyncio
import logging
import threading

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from fastapi_neo4j_healthcheck import Neo4jHealthCheck, create_neo4j_health_router


class MockAsyncDriver:
    def __init__(self, should_succeed=True, delay=0.0):
        self.should_succeed = should_succeed
        self.delay = delay

    async def execute_query(self, query, database_=None):
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if not self.should_succeed:
            raise RuntimeError("Database connection refused")
        return [({"ping": 1}, None, None)]


class MockSyncDriver:
    def __init__(self, should_succeed=True):
        self.should_succeed = should_succeed

    def execute_query(self, query, database_=None):
        if not self.should_succeed:
            raise ConnectionError("Neo4j node unreachable")
        return [({"ping": 1}, None, None)]


@pytest.mark.asyncio
async def test_async_driver_healthy():
    driver = MockAsyncDriver(should_succeed=True)
    checker = Neo4jHealthCheck(driver_provider=driver, database="neo4j")
    result = await checker.check_health()

    assert result["status"] == "healthy"
    assert result["database"] == "neo4j"
    assert result["details"]["connected"] is True
    assert result["latency_ms"] >= 0.0


@pytest.mark.asyncio
async def test_async_driver_unhealthy():
    driver = MockAsyncDriver(should_succeed=False)
    checker = Neo4jHealthCheck(driver_provider=driver)
    result = await checker.check_health()

    assert result["status"] == "unhealthy"
    assert result["details"]["connected"] is False
    assert result["details"]["error"] == "RuntimeError"
    assert "refused" not in str(result)


@pytest.mark.asyncio
async def test_async_driver_timeout():
    driver = MockAsyncDriver(should_succeed=True, delay=0.5)
    checker = Neo4jHealthCheck(driver_provider=driver, timeout=0.1)
    result = await checker.check_health()

    assert result["status"] == "unhealthy"
    assert result["details"]["connected"] is False
    assert result["details"]["error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_sync_driver_healthy():
    driver = MockSyncDriver(should_succeed=True)
    checker = Neo4jHealthCheck(driver_provider=driver)
    result = await checker.check_health()

    assert result["status"] == "healthy"
    assert result["details"]["connected"] is True


@pytest.mark.asyncio
async def test_sync_driver_unhealthy():
    driver = MockSyncDriver(should_succeed=False)
    checker = Neo4jHealthCheck(driver_provider=driver)
    result = await checker.check_health()

    assert result["status"] == "unhealthy"
    assert result["details"]["connected"] is False
    assert result["details"]["error"] == "ConnectionError"
    assert "unreachable" not in str(result)


@pytest.mark.asyncio
async def test_callable_driver_provider():
    driver = MockAsyncDriver(should_succeed=True)
    def provider():
        return driver

    checker = Neo4jHealthCheck(driver_provider=provider)
    result = await checker.check_health()

    assert result["status"] == "healthy"


@pytest.mark.asyncio
async def test_router_integration_healthy():
    driver = MockAsyncDriver(should_succeed=True)
    app = FastAPI()
    router = create_neo4j_health_router(driver_provider=driver, prefix="/health")
    app.include_router(router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"


@pytest.mark.asyncio
async def test_router_integration_unhealthy():
    driver = MockAsyncDriver(should_succeed=False)
    app = FastAPI()
    router = create_neo4j_health_router(
        driver_provider=driver, prefix="/healthcheck", unhealthy_status_code=503
    )
    app.include_router(router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/healthcheck")
        assert response.status_code == 503
        data = response.json()
        assert data["status"] == "unhealthy"


class AsyncVerifyOnlyDriver:
    def __init__(self, fail=False):
        self.fail = fail

    async def verify_connectivity(self):
        if self.fail:
            raise RuntimeError("bolt://secret-host:7687 refused")


class SyncVerifyOnlyDriver:
    def __init__(self, fail=False):
        self.fail = fail

    def verify_connectivity(self):
        if self.fail:
            raise OSError("secret-host:7687 refused")


class BlockingSyncDriver:
    def __init__(self):
        self.release = threading.Event()

    def execute_query(self, query, database_=None):
        self.release.wait(timeout=5)
        return []


@pytest.mark.asyncio
async def test_no_driver():
    result = await Neo4jHealthCheck(driver_provider=None).check_health()
    assert result["status"] == "unhealthy"
    assert result["database"] == "default"
    assert result["details"] == {"connected": False, "error": "No driver provided"}


@pytest.mark.asyncio
async def test_async_verify_connectivity_healthy():
    result = await Neo4jHealthCheck(AsyncVerifyOnlyDriver()).check_health()
    assert result["status"] == "healthy"


@pytest.mark.asyncio
async def test_async_verify_connectivity_unhealthy():
    result = await Neo4jHealthCheck(AsyncVerifyOnlyDriver(fail=True)).check_health()
    assert result["status"] == "unhealthy"
    assert result["details"]["error"] == "RuntimeError"


@pytest.mark.asyncio
async def test_sync_verify_connectivity_healthy():
    result = await Neo4jHealthCheck(SyncVerifyOnlyDriver()).check_health()
    assert result["status"] == "healthy"


@pytest.mark.asyncio
async def test_sync_verify_connectivity_unhealthy():
    result = await Neo4jHealthCheck(SyncVerifyOnlyDriver(fail=True)).check_health()
    assert result["status"] == "unhealthy"
    assert result["details"]["error"] == "OSError"


@pytest.mark.asyncio
async def test_bad_driver_type():
    result = await Neo4jHealthCheck(driver_provider=object()).check_health()
    assert result["status"] == "unhealthy"
    assert result["details"]["error"] == "ValueError"


@pytest.mark.asyncio
async def test_sync_driver_timeout():
    driver = BlockingSyncDriver()
    checker = Neo4jHealthCheck(driver_provider=driver, timeout=0.1)
    try:
        result = await checker.check_health()
    finally:
        driver.release.set()
    assert result["status"] == "unhealthy"
    assert result["details"]["error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_hung_sync_check_does_not_starve_default_executor():
    driver = BlockingSyncDriver()
    checker = Neo4jHealthCheck(driver_provider=driver, timeout=0.05)
    try:
        await checker.check_health()
        loop = asyncio.get_running_loop()
        value = await asyncio.wait_for(loop.run_in_executor(None, lambda: 42), timeout=1)
    finally:
        driver.release.set()
    assert value == 42


@pytest.mark.asyncio
async def test_expose_errors_returns_message():
    driver = MockAsyncDriver(should_succeed=False)
    result = await Neo4jHealthCheck(driver, expose_errors=True).check_health()
    assert result["details"]["error"] == "Database connection refused"


@pytest.mark.asyncio
async def test_expose_errors_falls_back_to_class_name():
    driver = MockAsyncDriver(should_succeed=True, delay=0.5)
    result = await Neo4jHealthCheck(driver, timeout=0.05, expose_errors=True).check_health()
    assert result["details"]["error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_full_error_is_logged(caplog):
    driver = MockAsyncDriver(should_succeed=False)
    with caplog.at_level(logging.ERROR, logger="fastapi_neo4j_healthcheck.health"):
        await Neo4jHealthCheck(driver).check_health()
    record = caplog.records[-1]
    assert record.exc_info is not None
    assert "Database connection refused" in str(record.exc_info[1])


@pytest.mark.asyncio
async def test_router_hides_error_details_by_default():
    app = FastAPI()
    app.include_router(create_neo4j_health_router(MockAsyncDriver(should_succeed=False)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get("/healthcheck")).json()
    assert body["details"]["error"] == "RuntimeError"


@pytest.mark.asyncio
async def test_router_expose_errors():
    app = FastAPI()
    app.include_router(
        create_neo4j_health_router(MockAsyncDriver(should_succeed=False), expose_errors=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get("/healthcheck")).json()
    assert body["details"]["error"] == "Database connection refused"


@pytest.mark.asyncio
async def test_liveness_not_registered_by_default():
    app = FastAPI()
    app.include_router(create_neo4j_health_router(MockAsyncDriver()))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/livez")).status_code == 404


@pytest.mark.asyncio
async def test_liveness_ok_even_when_neo4j_is_down():
    driver = MockAsyncDriver(should_succeed=False)
    app = FastAPI()
    app.include_router(create_neo4j_health_router(driver, liveness_prefix="/livez"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        live = await client.get("/livez")
        ready = await client.get("/healthcheck")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}
    assert ready.status_code == 503


@pytest.mark.asyncio
async def test_liveness_does_not_call_the_driver():
    calls = []

    class CountingDriver(MockAsyncDriver):
        async def execute_query(self, query, database_=None):
            calls.append(query)
            return await super().execute_query(query, database_)

    app = FastAPI()
    app.include_router(create_neo4j_health_router(CountingDriver(), liveness_prefix="/livez"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/livez")
    assert calls == []
