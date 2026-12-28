# @role: 复用 .venv 的低扰动 NDJSON-RPC 隔离推理子进程
"""独立隔离 ONNX 推理子进程（NDJSON-RPC over stdio）。

职责与低扰动护栏：
1. 启动即通过 `lower_process_priority(low_io=True)` 降为 BELOW_NORMAL + 低 I/O 优先级，
   避免批打标抢占 WebView2/DWM 与前台交互资源。
2. 所有业务日志仅写 `stderr`，`stdout` 独占 NDJSON 响应流；父进程关闭 `stdin` 后自动退出防孤儿。
3. 支持 `health`、`capabilities`、`load_profile`、`run_batch_tagger`、`run_batch_face`、
   `set_pacing`、`unload_models`、`shutdown`。
4. 批间执行可控 pacing 休眠（默认 15~30ms，前台忙碌心跳期自动延长至 60ms），
   切换同族模型时先卸载旧 ONNX Session 并 `gc.collect()` 释放显存。
"""

from __future__ import annotations

import gc
import json
import os
import sys
import threading
import time
import traceback
from typing import Any, Callable, TextIO

from .engines.face import OnnxFaceEngine
from .engines.preprocess import VIDEO_EXTENSIONS, iter_prefetched_media, shutdown_prefetch_pool, start_prefetch_stream
from .engines.runtime import get_available_providers, lower_process_priority, set_process_priority
from .engines.tagger import OnnxTaggerEngine
from .hardware import detect_hardware
from .models import ModelProfile, get_model_profile
from .worker_ipc import WorkerCommandIntake
from .worker_pacing import (
    DEFAULT_UI_BUSY_PACING_MS,
    MAX_PACING_MS,
    PACING_MODE_MS,
    PACING_PROFILES,
    _SLEEP_SLICE_S,
    _max_prefetch_workers,
    _resolve_pacing_ms,
    compute_effective_pacing_ms,
    run_sliced_pacing_sleep,
)

_STATIC_BATCH_ERR_MARKERS: tuple[str, ...] = ("shape", "batch", "dim", "got:", "expected:", "invalid_argument", "invalid argument")


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def _item_path(it: Any) -> str:
    return str(it.get("path") or "")


def _item_thumb(it: Any) -> str | None:
    return it.get("fallback_thumb_path")


def _is_static_batch_error(exc: Exception) -> bool:
    if isinstance(exc, NotImplementedError):
        return True
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in msg for marker in _STATIC_BATCH_ERR_MARKERS)


def _format_tagger_ok(media_id: int, res: Any, actual_precision: str = "fp32") -> dict[str, Any]:
    return {
        "media_id": media_id,
        "ok": True,
        "slice_count": int(res.slice_count),
        "actual_precision": str(actual_precision or "fp32").lower(),
        "tags": [
            {"name": t.name, "namespace": t.namespace, "score": round(float(t.score), 6)}
            for t in res.tags
        ],
        "rating_probs": {str(k): round(float(v), 6) for k, v in (res.rating_probs or {}).items()},
    }


def _slot_for_family(family: str) -> str:
    fam = str(family or "").strip().lower()
    if fam in ("tagger", "tagger_danbooru"):
        return "tagger"
    if fam in ("face", "face_detector"):
        return "face"
    return fam


class InferenceWorkerServer:
    """无状态外设依赖的 NDJSON-RPC 推理分发器（支持注入工厂函数做离线单测）。"""

    def __init__(
        self,
        *,
        models_root: str | None = None,
        pacing_mode: str = "balanced",
        fp16_enabled: bool | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        engine_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.default_models_root = models_root or os.path.join(os.getcwd(), "data", "ai_models")
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._engine_factory = engine_factory
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        if isinstance(pacing_mode, (int, float)) and not isinstance(pacing_mode, bool):
            self._pacing_mode: str = "balanced"
            self._base_pacing_ms: float = _resolve_pacing_ms(pacing_mode, 20.0)
        else:
            mode_key = str(pacing_mode or "").strip().lower()
            self._pacing_mode = mode_key if mode_key in PACING_MODE_MS else "balanced"
            self._base_pacing_ms = PACING_MODE_MS[self._pacing_mode]
        self._fp16_enabled: bool = _parse_bool(os.environ.get("PHANES_AI_FP16")) if fp16_enabled is None else bool(fp16_enabled)
        self._ui_busy_pacing_ms: float = DEFAULT_UI_BUSY_PACING_MS
        self._ui_busy_until: float = 0.0
        self._pacing_version: int = 0
        self._last_pacing_seq: int = 0
        self._priority_info: dict[str, Any] = {}
        self._priority_is_low: bool | None = None
        self._locked_pacing_mode: str | None = None
        self._shutdown_requested: bool = False
        self._engines: dict[str, dict[str, Any]] = {}
        self._pending_tagger_model: str | None = None
        self._static_batch_one_models: set[str] = set()
        self._default_provider_cache: str | None = None
        self._pacing_sleep_history: list[float] = []

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested

    def _sync_process_priority(self, mode: str, *, force: bool = False) -> None:
        with self._state_lock:
            eff_mode = self._locked_pacing_mode or mode
            target_low = eff_mode != "max"
            if not force and self._priority_is_low is target_low:
                return
            self._priority_is_low = target_low
            set_process_priority(low=target_low, low_io=target_low)

    def effective_pacing_ms(self, mode_override: str | None = None, *, strict_profile: bool = False) -> float:
        with self._state_lock:
            cur_mode, cur_base, busy_until, busy_ms = self._pacing_mode, self._base_pacing_ms, self._ui_busy_until, self._ui_busy_pacing_ms
        return compute_effective_pacing_ms(
            cur_mode, cur_base, busy_until, busy_ms, self._clock(),
            mode_override=mode_override, strict_profile=strict_profile,
        )

    def _apply_pacing_sleep(self, mode_override: str | None = None, *, strict_profile: bool = False) -> float:
        ms = self.effective_pacing_ms(mode_override, strict_profile=strict_profile)
        return run_sliced_pacing_sleep(
            ms, sleep_fn=self._sleep, history=self._pacing_sleep_history,
            should_abort=lambda: self._shutdown_requested or self._stop_event.is_set() or self.effective_pacing_ms(mode_override, strict_profile=strict_profile) <= 0,
        )

    def _resolve_provider(self, explicit: str | None) -> str:
        if explicit and str(explicit).strip():
            return str(explicit).strip()
        if self._default_provider_cache is None:
            try:
                rec = detect_hardware(available_providers=get_available_providers())
                self._default_provider_cache = rec.provider
            except Exception:
                self._default_provider_cache = "CPUExecutionProvider"
        return self._default_provider_cache

    def _unload_family(self, family: str | None = None) -> list[str]:
        targets = [_slot_for_family(family)] if family else list(self._engines.keys())
        unloaded: list[str] = []
        for fam in targets:
            entry = self._engines.pop(fam, None)
            if entry is not None:
                unloaded.append(f"{fam}:{entry['model_id']}")
        if unloaded:
            gc.collect()
        return unloaded

    def _load_engine(
        self,
        model_id: str,
        *,
        models_root: str | None = None,
        provider: str | None = None,
        device_id: int = 0,
        strict_gpu: bool = False,
        fp16_enabled: bool | None = None,
    ) -> tuple[ModelProfile, Any]:
        profile = get_model_profile(model_id)
        fam = _slot_for_family(profile.family)
        eff_root = models_root or self.default_models_root
        eff_provider = self._resolve_provider(provider)
        with self._state_lock:
            if fp16_enabled is not None:
                self._fp16_enabled = _parse_bool(fp16_enabled)
            eff_fp16 = self._fp16_enabled
            existing = self._engines.get(fam)
        if existing is not None:
            same_model = existing["model_id"] == profile.model_id
            same_prov = existing["provider"] == eff_provider
            same_fp16 = (fam != "tagger") or (bool(getattr(existing["engine"], "fp16_enabled", eff_fp16)) == eff_fp16)
            if same_model and same_prov and same_fp16:
                with self._state_lock:
                    if fam == "tagger" and self._pending_tagger_model == profile.model_id:
                        self._pending_tagger_model = None
                return profile, existing["engine"]
            self._unload_family(fam)

        extra_kw: dict[str, Any] = {"fp16_enabled": eff_fp16} if fam == "tagger" else {}
        with self._state_lock:
            self._priority_is_low = None
            set_process_priority(low=True, low_io=False)
        try:
            if self._engine_factory is not None:
                engine = self._engine_factory(profile, models_root=eff_root, provider=eff_provider, device_id=device_id, strict_gpu=strict_gpu, **extra_kw)
            elif fam == "tagger":
                engine = OnnxTaggerEngine(profile, models_root=eff_root, provider=eff_provider, device_id=device_id, strict_gpu=strict_gpu, fp16_enabled=eff_fp16)
            elif fam == "face":
                engine = OnnxFaceEngine(profile, models_root=eff_root, provider=eff_provider, device_id=device_id, strict_gpu=strict_gpu)
            else:
                raise ValueError(f"不支持的模型家族: {profile.family}")
        finally:
            self._sync_process_priority(self._pacing_mode, force=True)

        with self._state_lock:
            self._engines[fam] = {"model_id": profile.model_id, "provider": eff_provider, "engine": engine, "profile": profile}
            if fam == "tagger" and self._pending_tagger_model == profile.model_id:
                self._pending_tagger_model = None
        return profile, engine

    def handle_command(self, cmd: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        p = params if isinstance(params, dict) else {}
        if cmd == "health":
            with self._state_lock:
                loaded = {fam: info["model_id"] for fam, info in self._engines.items()}
                pm, base_ms, busy_until, fp16 = self._pacing_mode, self._base_pacing_ms, self._ui_busy_until, self._fp16_enabled
                prio = dict(self._priority_info)
            return {
                "status": "ok",
                "pid": os.getpid(),
                "loaded_models": loaded,
                "pacing_mode": pm,
                "pacing_ms": self.effective_pacing_ms(),
                "base_pacing_ms": base_ms,
                "ui_busy": self._clock() < busy_until,
                "fp16_enabled": fp16,
                "priority": prio,
            }
        if cmd == "capabilities":
            avail_providers = get_available_providers()
            rec = detect_hardware(available_providers=avail_providers)
            return {"python_version": sys.version.split()[0], "pid": os.getpid(), "available_providers": avail_providers, "hardware": rec.to_dict()}
        if cmd == "load_profile":
            model_id = str(p.get("model_id") or "").strip()
            if not model_id:
                raise ValueError("load_profile 缺少 model_id")
            profile, eng = self._load_engine(
                model_id,
                models_root=p.get("models_root"),
                provider=p.get("provider"),
                device_id=int(p.get("device_id") or 0),
                strict_gpu=bool(p.get("strict_gpu", False)),
                fp16_enabled=p.get("fp16_enabled"),
            )
            slot_fam = _slot_for_family(profile.family)
            return {
                "loaded": True,
                "family": profile.family,
                "slot": slot_fam,
                "model_id": profile.model_id,
                "provider": self._engines[slot_fam]["provider"],
                "fp16_enabled": self._fp16_enabled,
                "actual_precision": getattr(eng, "actual_precision", "fp32"),
                "loaded_models": {fam: info["model_id"] for fam, info in self._engines.items()},
            }
        if cmd == "set_pacing":
            return self._cmd_set_pacing(p)
        if cmd == "unload_models":
            fam = str(p.get("family") or "").strip() or None
            unloaded = self._unload_family(fam)
            return {"unloaded": unloaded, "loaded_models": {k: v["model_id"] for k, v in self._engines.items()}}
        if cmd == "shutdown":
            unloaded = self._unload_family(None)
            self._shutdown_requested = True
            self._stop_event.set()
            shutdown_prefetch_pool(wait=False)
            return {"shutdown": True, "unloaded": unloaded}
        if cmd == "run_batch_tagger":
            return self._cmd_run_batch_tagger(p)
        if cmd == "run_batch_face":
            return self._cmd_run_batch_face(p)
        raise ValueError(f"未知命令: {cmd}")

    def _cmd_set_pacing(self, p: dict[str, Any]) -> dict[str, Any]:
        with self._state_lock:
            changed = False
            if "pacing_seq" in p and p["pacing_seq"] is not None:
                try:
                    self._last_pacing_seq = max(self._last_pacing_seq, int(p["pacing_seq"]))
                except (TypeError, ValueError):
                    pass
            if "pacing_ms" in p and p["pacing_ms"] is not None:
                raw_val = p["pacing_ms"]
                self._base_pacing_ms = _resolve_pacing_ms(raw_val, self._base_pacing_ms)
                if isinstance(raw_val, str):
                    key = raw_val.strip().lower()
                    if key in PACING_MODE_MS:
                        self._pacing_mode, changed = key, True
                elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                    if self._pacing_mode == "max" and self._base_pacing_ms > 0.0:
                        self._pacing_mode = "balanced"
                    changed = True
            elif "pacing_mode" in p and p["pacing_mode"] is not None:
                raw_mode = p["pacing_mode"]
                if isinstance(raw_mode, (int, float)) and not isinstance(raw_mode, bool):
                    self._base_pacing_ms = _resolve_pacing_ms(raw_mode, self._base_pacing_ms)
                    if self._pacing_mode == "max" and self._base_pacing_ms > 0.0:
                        self._pacing_mode = "balanced"
                    changed = True
                else:
                    key = str(raw_mode).strip().lower()
                    if key in PACING_MODE_MS:
                        self._pacing_mode, self._base_pacing_ms, changed = key, PACING_MODE_MS[key], True
            if changed:
                self._pacing_version += 1
            if "ui_busy_ms" in p and p["ui_busy_ms"] is not None:
                self._ui_busy_pacing_ms = _resolve_pacing_ms(p["ui_busy_ms"], DEFAULT_UI_BUSY_PACING_MS)
            if "fp16_enabled" in p and p["fp16_enabled"] is not None:
                self._fp16_enabled = _parse_bool(p["fp16_enabled"])
            ttl = float(p.get("ui_busy_ttl_s") or 0.0)
            if ttl > 0:
                self._ui_busy_until = max(self._ui_busy_until, self._clock() + min(ttl, 30.0))
            elif p.get("clear_ui_busy"):
                self._ui_busy_until = 0.0
            pm, base_ms, busy_until, fp16 = self._pacing_mode, self._base_pacing_ms, self._ui_busy_until, self._fp16_enabled
        self._sync_process_priority(pm)
        return {"pacing_mode": pm, "base_pacing_ms": base_ms, "effective_pacing_ms": self.effective_pacing_ms(), "ui_busy": self._clock() < busy_until, "fp16_enabled": fp16}

    def _maybe_prefetch_req(self, req: dict[str, Any]) -> Any | None:
        cmd = str(req.get("cmd") or "").strip()
        p = req.get("params") if isinstance(req.get("params"), dict) else {}
        model_id = str(p.get("model_id") or "").strip()
        if cmd == "load_profile":
            if model_id:
                try:
                    if _slot_for_family(get_model_profile(model_id).family) == "tagger":
                        with self._state_lock:
                            self._pending_tagger_model = model_id
                except Exception:
                    pass
            return None
        if cmd != "run_batch_tagger" or not model_id:
            return None
        items = p.get("items")
        if not isinstance(items, list) or not items:
            return None
        with self._state_lock:
            if self._shutdown_requested or self._stop_event.is_set():
                return None
            existing = self._engines.get("tagger")
            if existing is None or existing["model_id"] != model_id:
                self._pending_tagger_model = model_id
                return None
            if self._pending_tagger_model and self._pending_tagger_model != model_id:
                return None
            exp_prov = str(p.get("provider") or "").strip()
            if exp_prov and exp_prov != existing["provider"]:
                return None
            if bool(getattr(existing["engine"], "fp16_enabled", self._fp16_enabled)) != self._fp16_enabled:
                return None
            raw_mode = str(p.get("pacing_mode") or "").strip().lower()
            if bool(p.get("lock_pacing", False)):
                eff_mode = raw_mode if raw_mode in PACING_PROFILES else "balanced"
            else:
                req_seq = p.get("pacing_seq")
                stale = False
                if req_seq is not None:
                    try:
                        stale = int(req_seq) < self._last_pacing_seq
                    except (TypeError, ValueError):
                        stale = False
                eff_mode = raw_mode if (not stale and raw_mode in PACING_PROFILES) else self._pacing_mode
            if eff_mode != "max":
                return None
            profile = existing.get("profile")
        if profile is None:
            return None
        prof = PACING_PROFILES["max"]
        num_workers = max(1, int(p.get("prefetch_workers") or prof["num_workers"]))
        return start_prefetch_stream(items, profile, path_getter=_item_path, thumb_getter=_item_thumb, num_workers=num_workers, max_queue_size=int(prof["max_queue_size"]), lower_priority=bool(prof["lower_priority"]), stop_event=self._stop_event)

    def _cmd_run_batch_tagger(self, p: dict[str, Any], prefetched: Any = None) -> dict[str, Any]:
        stream: Any = None
        lock_pacing = bool(p.get("lock_pacing", False))
        locked_installed = False
        try:
            model_id = str(p.get("model_id") or "").strip()
            items = list(p.get("items") or [])
            if not model_id:
                raise ValueError("run_batch_tagger 缺少 model_id")
            profile, engine = self._load_engine(model_id, models_root=p.get("models_root"), provider=p.get("provider"), device_id=int(p.get("device_id") or 0), strict_gpu=bool(p.get("strict_gpu", False)))
            store_thresholds = p.get("store_thresholds")
            top_k = int(p.get("top_k") or 60)
            if not items:
                return {"model_id": profile.model_id, "results": [], "pacing_ms": 0.0}

            with self._state_lock:
                start_pacing_ver, last_seq, live_mode = self._pacing_version, self._last_pacing_seq, self._pacing_mode
            raw_eff = str(p.get("pacing_mode") or "").strip().lower()
            if lock_pacing:
                req_mode = raw_eff if raw_eff in PACING_PROFILES else "balanced"
                with self._state_lock:
                    self._locked_pacing_mode = req_mode
                locked_installed = True
            else:
                req_seq = p.get("pacing_seq")
                stale_req_mode = False
                if req_seq is not None:
                    try:
                        stale_req_mode = int(req_seq) < last_seq
                    except (TypeError, ValueError):
                        stale_req_mode = False
                req_mode = raw_eff if (not stale_req_mode and raw_eff in PACING_PROFILES) else live_mode

            def _current_mode() -> str:
                if lock_pacing:
                    return req_mode
                with self._state_lock:
                    return self._pacing_mode if self._pacing_version != start_pacing_ver else req_mode

            eff_mode = _current_mode()
            self._sync_process_priority(eff_mode)
            prof = PACING_PROFILES[eff_mode]
            num_workers = max(1, int(p.get("prefetch_workers") or prof["num_workers"]))
            max_queue_size = int(prof["max_queue_size"])
            lower_priority = bool(prof["lower_priority"])
            if not p.get("prefetch_workers") and eff_mode == "balanced" and any(os.path.splitext(_item_path(it))[1].lower() in VIDEO_EXTENSIONS for it in items):
                num_workers = max(num_workers, min(2, max(1, (os.cpu_count() or 2) // 2)))
                max_queue_size = max(max_queue_size, 4)
            req_gpu_batch = p.get("gpu_batch_size")

            def _eff_gpu_batch(mode: str) -> int:
                if mode != "max":
                    return 1
                raw_bs = req_gpu_batch if req_gpu_batch is not None else PACING_PROFILES["max"]["gpu_batch_size"]
                return max(1, min(32, int(raw_bs)))

            predict_batch_fn = getattr(engine, "predict_batch", None)
            order_map = {id(it): idx for idx, it in enumerate(items)}
            indexed_results: list[tuple[int, dict[str, Any]]] = []
            pending: list[tuple[int, int, Any]] = []
            pending_tensors = 0
            batch_disabled = False
            slept_total_ms = 0.0

            def _tensor_count(prepared: Any) -> int:
                tensors = getattr(prepared, "tensors", None)
                return max(1, len(tensors)) if tensors is not None else 1

            def _can_batch(mode: str) -> bool:
                return not batch_disabled and mode == "max" and _eff_gpu_batch(mode) > 1 and profile.model_id not in self._static_batch_one_models and callable(predict_batch_fn)

            def _run_single(idx: int, mid: int, prepared: Any) -> None:
                try:
                    res = engine.predict_media(prepared, top_k=top_k, store_thresholds=store_thresholds)
                    indexed_results.append((idx, _format_tagger_ok(mid, res, getattr(engine, "actual_precision", "fp32"))))
                except Exception as exc:
                    indexed_results.append((idx, {"media_id": mid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}))

            def _flush_pending() -> None:
                nonlocal batch_disabled, pending_tensors
                if not pending: return
                chunk = list(pending); pending.clear(); pending_tensors = 0
                if not _can_batch(_current_mode()) or len(chunk) == 1:
                    for idx, mid, prepared in chunk: _run_single(idx, mid, prepared)
                    return
                try:
                    batch_out = predict_batch_fn([prepared for _, _, prepared in chunk], top_k=top_k, store_thresholds=store_thresholds)
                    if len(batch_out) != len(chunk):
                        raise RuntimeError(f"predict_batch shape mismatch: expected {len(chunk)} results, got {len(batch_out)}")
                    prec = str(getattr(engine, "actual_precision", "fp32") or "fp32").lower()
                    for (idx, mid, _), res in zip(chunk, batch_out):
                        indexed_results.append((idx, _format_tagger_ok(mid, res, prec)))
                except Exception as exc:
                    if _is_static_batch_error(exc):
                        self._static_batch_one_models.add(profile.model_id); batch_disabled = True
                        sys.stderr.write(f"[ai-worker] WARN 模型 {profile.model_id} 不支持动态 batch，已自动降级为逐张推理: {exc}\n"); sys.stderr.flush()
                    for idx, mid, prepared in chunk: _run_single(idx, mid, prepared)

            if prefetched is not None and getattr(prefetched, "model_id", None) == profile.model_id:
                stream, prefetched = prefetched, None
                pf_iter: Any = stream
            else:
                if prefetched is not None:
                    try: prefetched.close()
                    except Exception: pass
                    prefetched = None
                pf_iter = iter_prefetched_media(items, profile, path_getter=_item_path, thumb_getter=_item_thumb, num_workers=num_workers, max_queue_size=max_queue_size, lower_priority=lower_priority)

            fallback_seq = len(items)
            for pf in pf_iter:
                it = pf.item
                idx = order_map.get(id(it), fallback_seq)
                if idx == fallback_seq: fallback_seq += 1
                mid = int(it["media_id"])
                if pf.error is not None or pf.prepared is None:
                    indexed_results.append((idx, {"media_id": mid, "ok": False, "error": f"{type(pf.error).__name__}: {pf.error}"}))
                    continue
                cur_mode = _current_mode()
                if _can_batch(cur_mode):
                    cap, t_cnt = _eff_gpu_batch(cur_mode), _tensor_count(pf.prepared)
                    if pending and pending_tensors + t_cnt > cap:
                        _flush_pending(); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)
                    if t_cnt >= cap:
                        _run_single(idx, mid, pf.prepared); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)
                    else:
                        pending.append((idx, mid, pf.prepared)); pending_tensors += t_cnt
                        if pending_tensors >= cap:
                            _flush_pending(); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)
                else:
                    if pending:
                        _flush_pending(); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)
                    _run_single(idx, mid, pf.prepared); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)

            if pending:
                _flush_pending(); slept_total_ms += self._apply_pacing_sleep(_current_mode(), strict_profile=lock_pacing)
            indexed_results.sort(key=lambda pair: pair[0])
            return {"model_id": profile.model_id, "results": [entry for _, entry in indexed_results], "pacing_ms": round(slept_total_ms, 2)}
        finally:
            if locked_installed:
                with self._state_lock:
                    self._locked_pacing_mode = None
                    restore_mode = self._pacing_mode
                self._sync_process_priority(restore_mode)
            for h in (prefetched, stream):
                if h is not None and callable(getattr(h, "close", None)):
                    try:
                        h.close()
                    except Exception:
                        pass

    def _cmd_run_batch_face(self, p: dict[str, Any]) -> dict[str, Any]:
        from PIL import Image
        from .engines.preprocess import VIDEO_EXTENSIONS, extract_video_keyframes

        model_id = str(p.get("model_id") or "").strip()
        items = list(p.get("items") or [])
        if not model_id:
            raise ValueError("run_batch_face 缺少 model_id")
        profile, engine = self._load_engine(model_id, models_root=p.get("models_root"), provider=p.get("provider"), device_id=int(p.get("device_id") or 0), strict_gpu=bool(p.get("strict_gpu", False)))
        score_thresh, iou_thresh, max_faces = float(p.get("score_thresh", 0.5)), float(p.get("iou_thresh", 0.4)), int(p.get("max_faces", 16))
        results: list[dict[str, Any]] = []
        for it in items:
            mid = int(it["media_id"])
            path, fallback = str(it.get("path") or ""), str(it.get("fallback_thumb_path") or "")
            img_path = path if (path and os.path.isfile(path)) else fallback
            if not img_path or not os.path.isfile(img_path):
                results.append({"media_id": mid, "ok": False, "error": "FileNotFoundError: media not found"})
                continue
            try:
                if os.path.splitext(img_path)[1].lower() in VIDEO_EXTENSIONS:
                    frames, _used_thumb = extract_video_keyframes(
                        img_path,
                        max_frames=1,
                        fallback_thumb_path=(fallback or None),
                    )
                    rgb = frames[0]
                else:
                    with Image.open(img_path) as im:
                        rgb = im.convert("RGB")
                dets = engine.detect_faces(rgb, score_thresh=score_thresh, iou_thresh=iou_thresh, max_faces=max_faces)
                faces_out = [
                    {"face_index": idx, "bbox": [round(float(x), 2) for x in det.bbox], "score": round(float(det.score), 6),
                     "landmarks": [[round(float(c), 2) for c in pt] for pt in (det.landmarks.tolist() if hasattr(det.landmarks, "tolist") else (det.landmarks or []))]}
                    for idx, det in enumerate(dets)
                ]
                results.append({"media_id": mid, "ok": True, "faces": faces_out})
            except Exception as exc:
                results.append({"media_id": mid, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return {"model_id": profile.model_id, "results": results, "pacing_ms": self._apply_pacing_sleep()}

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        """主 NDJSON-RPC 循环；遇 EOF 或 shutdown 安全退出（支持快车道与跨 RPC 预取）。"""
        in_stream = stdin or sys.stdin
        owns_out_stream = False
        orig_py_stdout = sys.stdout
        if stdout is None:
            try:
                sys.stdout.flush()
                proto_fd = os.dup(1)
                os.dup2(2, 1)
                out_stream: TextIO = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
                sys.stdout = sys.stderr
                owns_out_stream = True
            except OSError:
                out_stream = sys.stdout
        else:
            out_stream = stdout
        self._priority_info = lower_process_priority(low_io=True)
        with self._state_lock:
            self._priority_is_low = True
        self._sync_process_priority(self._pacing_mode)
        if not self._priority_info.get("cpu_priority_lowered") or not self._priority_info.get("io_priority_lowered"):
            sys.stderr.write(f"[ai-worker] WARN 进程降优先级未完全生效: {json.dumps(self._priority_info, ensure_ascii=False)}\n")
            sys.stderr.flush()

        def _on_intake_error(msg: str) -> None:
            sys.stderr.write(f"[worker_proc] {msg}\n")
            sys.stderr.flush()

        intake = WorkerCommandIntake(
            in_stream,
            out_stream,
            fast_cmds=frozenset({"set_pacing", "health"}),
            on_fast_cmd=lambda cmd, params: self.handle_command(cmd, params),
            prefetch_cmds=frozenset({"run_batch_tagger", "load_profile"}),
            prefetch_starter=self._maybe_prefetch_req,
            on_shutdown=lambda: self._stop_event.set(),
            on_error=_on_intake_error,
        )
        intake.start()
        try:
            while not self._shutdown_requested:
                qcmd = intake.get(timeout=0.1)
                if qcmd is None:
                    if intake.eof:
                        break
                    continue
                if qcmd.eof:
                    qcmd.close_prefetched()
                    break
                req_id: Any = None
                try:
                    if qcmd.parse_error is not None:
                        raise qcmd.parse_error
                    req = qcmd.req or {}
                    req_id = req.get("id")
                    cmd = str(req.get("cmd") or "").strip()
                    params = req.get("params") if isinstance(req.get("params"), dict) else {}
                    pf = qcmd.prefetched
                    qcmd.prefetched = None
                    if pf is not None and cmd == "run_batch_tagger":
                        result = self._cmd_run_batch_tagger(params, prefetched=pf)
                    else:
                        if pf is not None:
                            try:
                                pf.close()
                            except Exception:
                                pass
                        result = self.handle_command(cmd, params)
                    intake.write_response({"id": req_id, "ok": True, "result": result})
                except Exception as exc:
                    qcmd.close_prefetched()
                    err_msg = f"{type(exc).__name__}: {exc}"
                    sys.stderr.write(f"[worker_proc] cmd error: {err_msg}\n{traceback.format_exc(limit=3)}\n")
                    sys.stderr.flush()
                    intake.write_error(req_id, exc)
        finally:
            self._stop_event.set()
            intake.close()
            self._unload_family(None)
            shutdown_prefetch_pool(wait=False)
            if owns_out_stream:
                try:
                    out_stream.close()
                except Exception:
                    pass
                sys.stdout = orig_py_stdout
        return 0


def main(argv: list[str] | None = None) -> int:
    _ = argv
    models_root = os.environ.get("PHANES_AI_MODELS_ROOT") or None
    pacing_mode = os.environ.get("PHANES_AI_PACING_MODE") or "balanced"
    fp16_enabled = _parse_bool(os.environ.get("PHANES_AI_FP16"))
    server = InferenceWorkerServer(models_root=models_root, pacing_mode=pacing_mode, fp16_enabled=fp16_enabled)
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
