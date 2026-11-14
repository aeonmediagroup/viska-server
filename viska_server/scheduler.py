"""Single-GPU residency scheduler with leased inference and FIFO admission."""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import numpy as np

from .asr import WhisperEngine
from .catalog import catalog, installed, model_path
from .config import STATE, Settings, root_path

log = logging.getLogger(__name__)
FATAL = ("illegal memory access", "device-side assert", "unspecified launch failure", "gpu is lost", "cuda_error_launch_failed", "cudaerrorillegaladdress")


class NotReady(Exception):
    pass


@dataclass
class Resident:
    engine: Any = None
    state: str = "unloaded"
    leases: int = 0
    last_use: float = 0
    failed_until: float = 0
    footprint: int = 0
    measured_vram_mb: int | None = None


class Scheduler:
    def __init__(self, settings: Settings, factory: Callable[[str, str, str, int], Any] = WhisperEngine, free_mb: Callable[[], int | None] | None = None, exit_hook: Callable[[int], None] = os._exit):
        self.settings = settings
        self.factory = factory
        self.free_mb = free_mb or self._nvml_free
        self.exit_hook = exit_hook
        self.gpu = ThreadPoolExecutor(max_workers=1, thread_name_prefix="viska-gpu")
        self.models: dict[str, Resident] = {}
        self._lock = asyncio.Lock()
        self._turn = asyncio.Condition()
        self._waiting: deque[tuple[object, str, object, bool]] = deque()
        self._active = False
        self._prefetch: deque[str] = deque()
        self._prefetch_worker: asyncio.Task[Any] | None = None
        self._streak = 0
        self._last_model = ""
        self._last_session: dict[object, int] = {}
        self._turn_number = 0
        self.job_started = 0.0
        self.job_audio_seconds = 0.0
        self.jobs_total = 0
        self.queue_max = 0
        self.last_non_home = time.monotonic()
        self._measurements = self._read_state()

    def total_mb(self) -> int | None:
        try:
            import pynvml  # type: ignore[import-not-found]
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(self.settings.device_config["gpu_index"])
            return int(pynvml.nvmlDeviceGetMemoryInfo(handle).total // 1048576)
        except Exception:  # noqa: BLE001 - optional monitoring
            return None

    def _nvml_free(self) -> int | None:
        try:
            import pynvml  # type: ignore[import-not-found]
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(self.settings.device_config["gpu_index"])
            return int(pynvml.nvmlDeviceGetMemoryInfo(handle).free // 1048576)
        except Exception:  # noqa: BLE001 - optional monitoring
            return None

    def _nvml_process(self) -> int | None:
        try:
            import pynvml  # type: ignore[import-not-found]
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(self.settings.device_config["gpu_index"])
            return sum(int(proc.usedGpuMemory) // 1048576 for proc in pynvml.nvmlDeviceGetComputeRunningProcesses(handle) if proc.pid == os.getpid())
        except Exception:  # noqa: BLE001 - optional monitoring
            return None

    def _read_state(self) -> dict[str, int]:
        try:
            return json.loads((root_path(STATE) / "state.json").read_text())["footprints"]
        except (ValueError, OSError, KeyError):
            return {}

    def _save_state(self) -> None:
        path = root_path(STATE) / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"schema": 1, "footprints": self._measurements}))
        temporary.replace(path)

    def _key(self, model_id: str, compute: str) -> str:
        # CT2 and device identity prevent reusing measurements across incompatible hardware.
        try:
            import ctranslate2  # type: ignore[import-untyped]
            version = ctranslate2.__version__
        except ImportError:
            version = "unknown"
        try:
            import pynvml  # type: ignore[import-not-found]
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(self.settings.device_config["gpu_index"])
            gpu_name = pynvml.nvmlDeviceGetName(handle)
        except Exception:  # noqa: BLE001 - optional monitoring
            gpu_name = self.settings.device
        return f"{model_id}:{compute}:{gpu_name}:{version}"

    def _footprint(self, model_id: str) -> int:
        compute = self.settings.compute_type
        options = ([compute] if compute != "auto" else (["int8_float16", "float16", "int8"] if self.settings.device != "cpu" else ["int8"]))
        measured = next((value for candidate in options if (value := self._measurements.get(self._key(model_id, candidate))) is not None), None)
        if measured:
            return measured
        return int(sum(f["size_bytes"] for f in catalog()[model_id]["files"]) * 1.3 / 1048576 + 300)

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        pending = asyncio.get_running_loop().run_in_executor(self.gpu, fn, *args)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            try:
                await asyncio.shield(pending)
            finally:
                raise

    def _fatal(self, exc: Exception) -> None:
        if any(marker in str(exc).lower() for marker in FATAL):
            log.critical("gpu_fatal type=%s", type(exc).__name__)
            self.exit_hook(70)

    async def _evict(self, model_id: str, park: bool = False) -> None:
        resident = self.models[model_id]
        if resident.leases or any(m == model_id for _, m, _, _ in self._waiting):
            raise NotReady("busy")
        try:
            if park:
                await self._call(resident.engine.park)
                resident.state = "cpu_parked"
            else:
                await self._call(resident.engine.unload)
                resident.engine = None
                await self._call(gc.collect)
                resident.state = "unloaded"
        except Exception as exc:  # noqa: BLE001 - GPU failures classified centrally
            self._fatal(exc)
            if resident.engine is not None:
                try:
                    await self._call(resident.engine.unload)
                except Exception as cleanup:  # noqa: BLE001 - park failure must not retain residency
                    self._fatal(cleanup)
            resident.engine = None
            await self._call(gc.collect)
            resident.state = "unloaded"

    async def ensure(self, model_id: str) -> Any:
        if not installed(model_id):
            raise NotReady("model_not_installed")
        async with self._lock:
            settings = self.settings
            r = self.models.setdefault(model_id, Resident())
            if r.state == "gpu":
                return r.engine
            if r.failed_until > time.monotonic():
                raise NotReady("model load backoff")
            need = self._footprint(model_id)
            budget = settings.memory["gpu_budget_mb"]
            home = settings.memory["home_model"]
            local = settings.proofread["local_vram_mb"]

            def device_ok() -> bool:
                free = self.free_mb()
                return free is None or free - settings.memory["reserve_mb"] >= need

            def budget_ok() -> bool:
                used = sum((v.footprint or self._footprint(k)) for k, v in self.models.items() if v.state == "gpu" and k != model_id)
                return not budget or used + need + local <= budget or (need + local > budget and not used)

            def fits() -> bool:
                return device_ok() and budget_ok()

            for key in sorted((k for k, v in self.models.items() if k not in (home, model_id) and v.state == "gpu" and not v.leases and not any(m == k for _, m, _, _ in self._waiting)), key=lambda k: self.models[k].last_use):
                if fits():
                    break
                await self._evict(key)
            keep_home = False
            if not fits() and home != model_id and home in self.models and self.models[home].state == "gpu":
                if settings.memory["keep_home_on_gpu"] and device_ok():
                    keep_home = True
                    log.info("budget_exceeded_keep_home model=%s", model_id)
                elif not self.models[home].leases and not any(m == home for _, m, _, _ in self._waiting):
                    if settings.memory["keep_home_on_gpu"]:
                        log.warning("home_parked_gpu_full model=%s", model_id)
                    parked = sum(v.state == "cpu_parked" for v in self.models.values())
                    await self._evict(home, park=parked < settings.memory["max_parked_models"])
            if not (device_ok() if keep_home else fits()):
                log.warning("insufficient_gpu_memory model=%s", model_id)
                raise NotReady("insufficient_gpu_memory")
            if budget and need + local > budget:
                log.warning("model_exceeds_budget model=%s", model_id)
            previous = r.state
            before = self._nvml_process()
            r.state = "loading"
            try:
                if previous == "cpu_parked":
                    try:
                        await self._call(r.engine.restore)
                    except Exception:  # noqa: BLE001 - a mismatched parked model reloads from disk
                        await self._call(r.engine.unload)
                        r.engine = None
                        await self._call(gc.collect)
                        r.engine = await self._call(self.factory, str(model_path(model_id)), settings.device, settings.compute_type, settings.device_config["gpu_index"])
                else:
                    r.engine = await self._call(self.factory, str(model_path(model_id)), settings.device, settings.compute_type, settings.device_config["gpu_index"])
                r.state = "gpu"
                r.footprint = need
                after = self._nvml_process()
                if before is not None and after is not None and after > before:
                    r.measured_vram_mb = after - before
                    r.footprint = max(need, after - before)
                    self._measurements[self._key(model_id, r.engine.compute_type if hasattr(r.engine, "compute_type") else settings.compute_type)] = r.footprint
                    self._save_state()
                r.last_use = time.monotonic()
                return r.engine
            except Exception as exc:
                self._fatal(exc)
                if r.engine is not None:
                    try:
                        await self._call(r.engine.unload)
                    except Exception as cleanup:  # noqa: BLE001 - failed load must release residency
                        self._fatal(cleanup)
                r.engine = None
                await self._call(gc.collect)
                r.state = "failed"
                r.failed_until = time.monotonic() + 60
                raise NotReady("model load failed") from exc

    @asynccontextmanager
    async def infer(self, model_id: str, session: object | None = None, *, low_priority: bool = False) -> AsyncIterator[Any]:
        marker = session or object()
        async with self._turn:
            if len(self._waiting) >= 32:
                raise NotReady("busy")
            ticket = (marker, model_id, object(), low_priority)
            self._waiting.append(ticket)
            self.queue_max = max(self.queue_max, len(self._waiting))
            try:
                while True:
                    waiting_other = any(mid != self._last_model for _, mid, _, _ in self._waiting)
                    preferred = self._last_model if self._streak < 2 and any(mid == self._last_model for _, mid, _, _ in self._waiting) else None
                    if self._streak >= 2 and waiting_other:
                        preferred = next(mid for _, mid, _, _ in self._waiting if mid != self._last_model)
                    # Live dictation takes precedence even across model preferences.
                    live = [job for job in self._waiting if not job[3]]
                    pool = live or list(self._waiting)
                    candidates = [job for job in pool if preferred is None or job[1] == preferred] or pool
                    first = min(candidates, key=lambda job: self._last_session.get(job[0], -1)) is ticket
                    if not self._active and first:
                        self._waiting.remove(ticket)
                        self._turn_number += 1
                        self._last_session[marker] = self._turn_number
                        if len(self._last_session) > 64:
                            waiting_sessions = {job[0] for job in self._waiting}
                            self._last_session = {key: turn for key, turn in self._last_session.items() if key in waiting_sessions or key is marker}
                        self._streak = self._streak + 1 if model_id == self._last_model else 1
                        self._last_model = model_id
                        self._active = True
                        break
                    await self._turn.wait()
            except BaseException:
                try:
                    self._waiting.remove(ticket)
                except ValueError:
                    pass
                self._turn.notify_all()
                raise
        r: Resident | None = None
        try:
            engine = await self.ensure(model_id)
            r = self.models[model_id]
            r.leases += 1
            self.job_started = time.monotonic()
            self.jobs_total += 1
            yield engine
        finally:
            if r and r.leases:
                r.leases -= 1
                r.last_use = time.monotonic()
            if model_id != self.settings.memory["home_model"]:
                self.last_non_home = time.monotonic()
            self.job_started = 0
            async with self._turn:
                self._active = False
                self._turn.notify_all()

    async def transcribe(self, model_id: str, audio: np.ndarray, language: str | None, session: object | None = None, initial_prompt: str = "") -> str:
        async with self.infer(model_id, session) as engine:
            self.job_audio_seconds = len(audio) / 16000
            try:
                text = str(await self._call(engine.transcribe, audio, language, initial_prompt))
                peak = self._nvml_process()
                other = sum(resident.footprint for key, resident in self.models.items() if key != model_id and resident.state == "gpu")
                candidate = max(0, peak - other) if peak is not None else 0
                if candidate:
                    self.models[model_id].measured_vram_mb = max(self.models[model_id].measured_vram_mb or 0, candidate)
                if candidate > self.models[model_id].footprint:
                    self.models[model_id].footprint = candidate
                    self._measurements[self._key(model_id, engine.compute_type if hasattr(engine, "compute_type") else self.settings.compute_type)] = candidate
                    self._save_state()
                return text
            except Exception as exc:
                self._fatal(exc)
                if "out of memory" in str(exc).lower():
                    for key, resident in list(self.models.items()):
                        if key != model_id and resident.state == "gpu" and not resident.leases:
                            await self._evict(key)
                    try:
                        return str(await self._call(engine.transcribe, audio, language, initial_prompt))
                    except Exception as retry:
                        self._fatal(retry)
                        raise NotReady("insufficient_gpu_memory") from retry
                raise
            finally:
                self.job_audio_seconds = 0

    async def transcribe_segments(self, model_id: str, audio: np.ndarray, language: str | None,
                                  session: object | None = None) -> list[tuple[float, float, str]]:
        async with self.infer(model_id, session, low_priority=True) as engine:
            self.job_audio_seconds = len(audio) / 16000
            try:
                return list(await self._call(engine.transcribe_segments, audio, language))
            except Exception as exc:
                self._fatal(exc)
                raise
            finally:
                self.job_audio_seconds = 0

    def prefetch(self, model_id: str) -> None:
        if model_id not in self._prefetch:
            self._prefetch.append(model_id)
        if self._prefetch_worker is None or self._prefetch_worker.done():
            self._prefetch_worker = asyncio.create_task(self._prefetch_loop())

    async def _prefetch_loop(self) -> None:
        while self._prefetch:
            async with self._turn:
                while self._active or self._waiting:
                    await self._turn.wait()
            model_id = self._prefetch.popleft()
            try:
                await self.ensure(model_id)
            except NotReady:
                pass

    async def reap(self) -> None:
        async with self._lock:
            now = time.monotonic()
            home = self.settings.memory["home_model"]
            for key, r in list(self.models.items()):
                if key != home and r.state == "gpu" and not r.leases and not self._waiting and now - r.last_use >= self.settings.memory["unload_after_minutes"] * 60:
                    parked = sum(v.state == "cpu_parked" for v in self.models.values())
                    await self._evict(key, park=parked < self.settings.memory["max_parked_models"])
            if home and installed(home) and self.models.get(home, Resident()).state != "gpu" and not self._active and not self._waiting and now - self.last_non_home >= self.settings.memory["return_home_after_minutes"] * 60:
                for key, r in list(self.models.items()):
                    if key != home and r.state == "gpu" and not r.leases:
                        await self._evict(key)
        if home and installed(home) and not self._active and not self._waiting and now - self.last_non_home >= self.settings.memory["return_home_after_minutes"] * 60 and self.models.get(home, Resident()).state != "gpu":
            try:
                await self.ensure(home)
            except NotReady:
                pass

    async def warm_home(self) -> None:
        home = self.settings.memory["home_model"]
        if home and installed(home):
            try:
                noise = (np.random.default_rng(0).standard_normal(16000) * 0.01).astype(np.float32)
                async with self.infer(home) as engine:
                    self.job_started = time.monotonic()
                    self.job_audio_seconds = 1.0
                    await self._call(engine.transcribe, noise, None, "", False)
                    peak = self._nvml_process()
                    other = sum(resident.footprint for key, resident in self.models.items() if key != home and resident.state == "gpu")
                    candidate = max(0, peak - other) if peak is not None else 0
                    if candidate > self.models[home].footprint:
                        self.models[home].footprint = candidate
                        self._measurements[self._key(home, engine.compute_type if hasattr(engine, "compute_type") else self.settings.compute_type)] = candidate
                        self._save_state()
                    self.job_audio_seconds = 0
            except Exception:  # noqa: BLE001 - readiness still proceeds
                log.error("home_model_load_failed model=%s", home)
            finally:
                self.job_audio_seconds = 0

    def close(self) -> None:
        if self._prefetch_worker is not None:
            self._prefetch_worker.cancel()
        self.gpu.shutdown(wait=False, cancel_futures=True)
