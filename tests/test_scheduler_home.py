"""GPU home residency, idle parking, and reload prefetch contracts."""
import logging
from dataclasses import replace

import numpy as np
import pytest
from test_core import TOKEN, FakeEngine, FakeProvider

from viska_server.app import create_app
from viska_server.config import Settings
from viska_server.scheduler import Scheduler


@pytest.fixture
def installed_models(monkeypatch):
    monkeypatch.setattr("viska_server.scheduler.installed", lambda _: True)
    monkeypatch.setattr("viska_server.app.installed", lambda _: True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keep_home", "free", "home_state", "log_message"),
    [
        (True, 5000, "gpu", "budget_exceeded_keep_home"),
        (True, 1800, "cpu_parked", "home_parked_gpu_full"),
        (False, 5000, "cpu_parked", None),
    ],
)
async def test_english_gpu_admission(installed_models, monkeypatch, caplog, keep_home, free, home_state, log_message):
    settings = Settings(token=TOKEN)
    settings = replace(settings, memory=settings.memory | {"keep_home_on_gpu": keep_home})
    home, english = settings.model_for("sv"), settings.model_for("en")
    schedule = Scheduler(
        settings, factory=FakeEngine,
        free_mb=lambda: free if schedule.models.get(home) and schedule.models[home].state == "gpu" else 5000,
    )
    monkeypatch.setattr(schedule, "_footprint", lambda _: 1300)
    try:
        caplog.set_level(logging.INFO, logger="viska_server.scheduler")
        await schedule.ensure(home)
        assert await schedule.transcribe(english, np.zeros(16000, dtype=np.float32), "en")
        assert schedule.models[home].state == home_state
        assert schedule.models[english].state == "gpu"
        if log_message:
            assert log_message in caplog.text
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_reap_parks_and_restores_english(installed_models, monkeypatch):
    settings = Settings(token=TOKEN)
    settings = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0, "unload_after_minutes": 1})
    created = []

    class Tracking(FakeEngine):
        def __init__(self, *args):
            super().__init__(*args)
            created.append(self)
            self.restores = 0

        def restore(self):
            self.restores += 1
            super().restore()

    schedule = Scheduler(settings, factory=Tracking, free_mb=lambda: 5000)
    monkeypatch.setattr(schedule, "_footprint", lambda _: 1300)
    english = settings.model_for("en")
    try:
        await schedule.ensure(english)
        schedule.models[english].last_use -= 120
        await schedule.reap()
        assert schedule.models[english].state == "cpu_parked"
        await schedule.ensure(english)
        assert schedule.models[english].state == "gpu"
        assert schedule.models[english].engine is created[0]
        assert created[0].restores == 1
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_reap_unloads_when_cpu_parking_full(installed_models, monkeypatch):
    settings = Settings(token=TOKEN)
    settings = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0, "unload_after_minutes": 1})
    schedule = Scheduler(settings, factory=FakeEngine, free_mb=lambda: 5000)
    monkeypatch.setattr(schedule, "_footprint", lambda _: 1300)
    home, english = settings.model_for("sv"), settings.model_for("en")
    try:
        await schedule.ensure(home)
        await schedule.ensure(english)
        await schedule._evict(home, park=True)
        schedule.models[english].last_use -= 120
        await schedule.reap()
        assert schedule.models[english].state == "unloaded"
        assert schedule.models[home].state == "cpu_parked"
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_reload_prefetches_new_installed_home(installed_models, monkeypatch):
    settings = Settings(token=TOKEN)
    settings = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0})
    schedule = Scheduler(settings, factory=FakeEngine, free_mb=lambda: 5000)
    monkeypatch.setattr(schedule, "_footprint", lambda _: 1300)
    app = create_app(settings, schedule, FakeProvider(), control_socket=False)
    old, new = settings.model_for("sv"), settings.model_for("en")
    requested = []
    monkeypatch.setattr(schedule, "prefetch", lambda mid: requested.append(mid))
    try:
        await schedule.ensure(old)
        updated = replace(settings, memory=settings.memory | {"home_model": new})
        await app.state.reload(updated)
        assert requested == [new]
        assert schedule.settings is updated
    finally:
        app.state.io.shutdown(wait=True)
        schedule.close()
