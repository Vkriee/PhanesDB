# @role: pip 镜像回退执行、代理构建、日志脱敏、进程树终止与依赖隔离自检辅助
"""本地 AI 依赖安装的底层子进程辅助函数（供 deps_installer.py 复用）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import urllib.request
from typing import Any, Callable, Mapping

from ..proxy_env import build_subprocess_proxy_env_for_project
from .runtime_env import CudaRuntimeStatus, resolve_nvidia_ort_package_spec

OFFICIAL_PYPI_INDEX = "https://pypi.org/simple"
CN_MIRROR_INDEXES: tuple[tuple[str, str], ...] = (
  ("清华大学镜像", "https://pypi.tuna.tsinghua.edu.cn/simple"),
  ("阿里云镜像", "https://mirrors.aliyun.com/pypi/simple/"),
)
_ACTIVE_PROXY_ENV_KEYS: tuple[str, ...] = (
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "ALL_PROXY",
  "http_proxy",
  "https_proxy",
  "all_proxy",
)

_RE_URL_CREDS = re.compile(r"(://)([^/\s:@]+):([^/\s@]+)(@)")
_RE_AUTH_HEADER = re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+|basic\s+)?)([^\s,;'\"]+)")


def sanitize_log_line(text: str) -> str:
  """脱敏日志中的代理账号密码与 Authorization 令牌。"""
  line = str(text or "").replace("\r", " ").strip()
  if not line:
    return ""
  line = _RE_URL_CREDS.sub(r"\1***:***\4", line)
  line = _RE_AUTH_HEADER.sub(r"\1***", line)
  return line[:500]


def has_active_proxy_env(env: Mapping[str, str] | None) -> bool:
  if not env:
    return False
  return any(str(env.get(k) or "").strip() for k in _ACTIVE_PROXY_ENV_KEYS)


def build_pip_proxy_env(project_root: str) -> dict[str, str]:
  try:
    env = build_subprocess_proxy_env_for_project(project_root)
    if isinstance(env, dict):
      return env
  except Exception:
    pass
  env = dict(os.environ)
  try:
    proxies = {str(k).lower(): str(v).strip() for k, v in (urllib.request.getproxies() or {}).items() if str(v).strip()}
  except Exception:
    proxies = {}
  http_p = proxies.get("http") or proxies.get("all") or ""
  https_p = proxies.get("https") or http_p
  if http_p and "://" not in http_p:
    http_p = f"http://{http_p}"
  if https_p and "://" not in https_p:
    https_p = f"http://{https_p}"
  if http_p:
    env["HTTP_PROXY"] = http_p
    env["http_proxy"] = http_p
  if https_p:
    env["HTTPS_PROXY"] = https_p
    env["https_proxy"] = https_p
  return env


def resolve_pip_index_candidates(env: Mapping[str, str] | None) -> list[tuple[str, str | None]]:
  if env is None:
    return [("默认源", None), ("官方 PyPI", OFFICIAL_PYPI_INDEX)]
  if has_active_proxy_env(env):
    return [("官方 PyPI（代理）", OFFICIAL_PYPI_INDEX), *CN_MIRROR_INDEXES]
  return [*CN_MIRROR_INDEXES, ("官方 PyPI", OFFICIAL_PYPI_INDEX)]


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
  try:
    if proc.poll() is not None:
      return
    proc.terminate()
    try:
      proc.wait(timeout=2.0)
      return
    except subprocess.TimeoutExpired:
      pass
    if os.name == "nt" and proc.pid:
      subprocess.run(
        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
      )
    if proc.poll() is None:
      proc.kill()
      proc.wait(timeout=2.0)
  except Exception:
    pass


def default_pip_runner(
  cmd: list[str],
  *,
  cwd: str,
  env: dict[str, str],
  log_cb: Callable[[str], None],
  cancel_event: threading.Event,
) -> int:
  kwargs: dict[str, Any] = {
    "cwd": cwd,
    "env": env,
    "stdout": subprocess.PIPE,
    "stderr": subprocess.STDOUT,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
    "bufsize": 1,
  }
  if os.name == "nt":
    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

  proc = subprocess.Popen(cmd, **kwargs)
  watcher_done = threading.Event()

  def _watch_cancel() -> None:
    while not watcher_done.is_set():
      if cancel_event.wait(0.1):
        terminate_process_tree(proc)
        return

  watcher = threading.Thread(target=_watch_cancel, daemon=True, name="ai-deps-cancel-watch")
  watcher.start()
  try:
    assert proc.stdout is not None
    for raw in proc.stdout:
      line = raw.strip()
      if line:
        log_cb(line)
      if cancel_event.is_set():
        terminate_process_tree(proc)
        return -1
    proc.wait()
    return int(proc.returncode or 0)
  finally:
    watcher_done.set()
    if cancel_event.is_set() and proc.poll() is None:
      terminate_process_tree(proc)
    watcher.join(timeout=1.0)


def _build_minimal_onnx_identity_bytes() -> bytes:
  """构造 63 字节的最小 ONNX Identity 模型（零 onnx 包依赖），用于校验真实推理会话是否激活目标后端。"""
  def _vi(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
      out.append((n & 0x7F) | 0x80)
      n >>= 7
    out.append(n)
    return bytes(out)

  def _ld(field: int, payload: bytes) -> bytes:
    return _vi((field << 3) | 2) + _vi(len(payload)) + payload

  def _vf(field: int, val: int) -> bytes:
    return _vi((field << 3) | 0) + _vi(val)

  def _tensor_io(name: str) -> bytes:
    dim = _ld(1, _vf(1, 1))
    tensor_type = _ld(1, _vf(1, 1) + _ld(2, dim))
    return _ld(1, name.encode("ascii")) + _ld(2, tensor_type)

  node = _ld(1, b"x") + _ld(2, b"y") + _ld(4, b"Identity")
  graph = _ld(1, node) + _ld(2, b"v") + _ld(11, _tensor_io("x")) + _ld(12, _tensor_io("y"))
  opset = _vf(2, 13)
  return _vf(1, 8) + _ld(7, graph) + _ld(8, opset)


_MINIMAL_PROBE_ONNX_HEX = _build_minimal_onnx_identity_bytes().hex()


def default_verify_runner(py_exe: str, backend: str) -> dict[str, Any]:
  req_provider = required_provider_for_backend(backend) or "CPUExecutionProvider"
  code = (
    "import json; "
    "import numpy as np; "
    "import onnxruntime as ort; "
    f"be = {backend!r}; req = {req_provider!r}; "
    "preload_err = ''; "
    "fn = getattr(ort, 'preload_dlls', None); "
    "exec(\"try:\\n  be == 'nvidia' and callable(fn) and fn(cuda=True, cudnn=True, msvc=True)\\nexcept Exception as e:\\n  preload_err = f'{type(e).__name__}: {e}'\"); "
    "avail = [str(p) for p in ort.get_available_providers()]; "
    "active = []; run_err = ''; "
    f"model = bytes.fromhex({_MINIMAL_PROBE_ONNX_HEX!r}); "
    "prov_arg = [req, 'CPUExecutionProvider'] if req != 'CPUExecutionProvider' else ['CPUExecutionProvider']; "
    "opts = ort.SessionOptions(); "
    "exec(\"if req == 'DmlExecutionProvider': opts.enable_mem_pattern = False; opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL\"); "
    "exec(\"if req in avail:\\n  try:\\n    sess = ort.InferenceSession(model, sess_options=opts, providers=prov_arg)\\n    active = [str(p) for p in sess.get_providers()]\\n    sess.run(None, {'x': np.array([1.0], dtype=np.float32)})\\n  except Exception as e:\\n    run_err = f'{type(e).__name__}: {e}'\"); "
    "err = run_err or (preload_err if req not in active else ''); "
    "ok = (req in active) and not run_err; "
    "print(json.dumps({'ok': bool(ok), 'providers': active or avail, 'available_providers': avail, 'version': str(getattr(ort, '__version__', '')), 'error': err}))"
  )
  kwargs: dict[str, Any] = {
    "capture_output": True,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
    "timeout": 45.0,
    "check": False,
  }
  if os.name == "nt":
    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
  try:
    proc = subprocess.run([py_exe, "-c", code], **kwargs)
  except Exception as exc:
    return {"ok": False, "providers": [], "error": f"{type(exc).__name__}: {exc}"}

  stdout = (proc.stdout or "").strip()
  stderr = (proc.stderr or "").strip()
  if proc.returncode != 0:
    return {"ok": False, "providers": [], "error": sanitize_log_line(stderr or stdout or f"退出码 {proc.returncode}")}
  last_line = stdout.splitlines()[-1] if stdout else "{}"
  try:
    data = json.loads(last_line)
    if isinstance(data, dict):
      raw_err = str(data.get("error") or "").strip()
      if not data.get("ok") and not raw_err and stderr:
        raw_err = stderr.splitlines()[-1]
      return {
        "ok": bool(data.get("ok", False)),
        "providers": [str(p) for p in (data.get("providers") or [])],
        "version": str(data.get("version") or ""),
        "error": sanitize_log_line(raw_err),
      }
  except Exception:
    pass
  return {"ok": False, "providers": [], "error": "无法解析依赖自检结果"}


def expected_package_for_backend(backend: str, cuda: CudaRuntimeStatus) -> tuple[str, str, bool]:
  """返回 (基础包名, 安装规格, 是否优先尝试 --no-deps)。"""
  if backend == "cpu":
    return "onnxruntime", "onnxruntime>=1.19.0", True
  if backend == "amd":
    return "onnxruntime-directml", "onnxruntime-directml>=1.19.0", True
  return "onnxruntime-gpu", resolve_nvidia_ort_package_spec(cuda), False


def required_provider_for_backend(backend: str) -> str | None:
  if backend == "nvidia":
    return "CUDAExecutionProvider"
  if backend == "amd":
    return "DmlExecutionProvider"
  return None


def friendly_verify_failure(backend: str, providers: list[str], error: str) -> str:
  if backend == "nvidia":
    if error:
      return f"NVIDIA CUDA 加速自检失败：{error}。请确认显卡驱动支持 CUDA 并已安装 Visual C++ 运行库。"
    return (
      "已安装 NVIDIA 加速包，但未检测到可用的 CUDA 执行后端（当前仅识别："
      + (", ".join(providers) if providers else "无")
      + "）。请升级 NVIDIA 显卡驱动或检查是否缺少 Visual C++ 2019/2022 运行库。"
    )
  if backend == "amd":
    if error:
      return f"AMD DirectML 加速自检失败：{error}。"
    return "已安装 AMD DirectML 加速包，但未检测到可用的 DmlExecutionProvider，请检查显卡驱动与 Windows DirectX 12 支持。"
  return f"CPU 推理依赖自检失败：{error or '未知错误'}"
