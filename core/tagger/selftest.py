# @role: 本地 .venv 实机 GPU / DirectML 冒烟自检 CLI
"""本地 .venv 实机 GPU / DirectML 防静默回落冒烟自检 CLI。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from typing import Any, Sequence

import numpy as np

from .engines.runtime import (
    create_ort_session,
    get_available_providers,
    lower_process_priority,
    ort_session_options,
)
from .hardware import detect_hardware


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    val = int(n)
    while True:
        chunk = val & 0x7F
        val >>= 7
        if val:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _pb_field_bytes(field_no: int, payload: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(payload)) + payload


def _pb_field_varint(field_no: int, val: int) -> bytes:
    return _encode_varint((field_no << 3) | 0) + _encode_varint(val)


def build_minimal_identity_onnx_bytes(dim: int = 4) -> bytes:
    """构造最小合法 ONNX Identity 模型（ir_version=7, opset=13），零 onnx 依赖。"""
    # TensorShapeProto.Dimension { dim_value: dim }
    dim_msg = _pb_field_varint(1, dim)
    shape_msg = _pb_field_bytes(1, dim_msg)
    # TypeProto.Tensor { elem_type: FLOAT(1), shape }
    tensor_type = _pb_field_varint(1, 1) + _pb_field_bytes(2, shape_msg)
    type_proto = _pb_field_bytes(1, tensor_type)

    val_x = _pb_field_bytes(1, b"x") + _pb_field_bytes(2, type_proto)
    val_y = _pb_field_bytes(1, b"y") + _pb_field_bytes(2, type_proto)
    node = (
        _pb_field_bytes(1, b"x")
        + _pb_field_bytes(2, b"y")
        + _pb_field_bytes(4, b"Identity")
    )
    graph = (
        _pb_field_bytes(1, node)
        + _pb_field_bytes(2, b"selftest_identity")
        + _pb_field_bytes(11, val_x)
        + _pb_field_bytes(12, val_y)
    )
    opset = _pb_field_varint(2, 13)
    return (
        _pb_field_varint(1, 7)
        + _pb_field_bytes(7, graph)
        + _pb_field_bytes(8, opset)
    )


def verify_gpu(*, ort_module: Any | None = None) -> dict[str, Any]:
    """执行 GPU 探测、ORT Provider 校验、DirectML 参数校验与实机微算子冒烟测试。"""
    avail = get_available_providers(ort_module=ort_module)
    hw = detect_hardware(available_providers=avail if avail else None)
    prio = lower_process_priority(low_io=True)

    report: dict[str, Any] = {
        "ok": True,
        "python": sys.version.split()[0],
        "available_providers": avail,
        "hardware": hw.to_dict(),
        "priority": prio,
        "session_check": None,
        "warnings": [],
    }

    if not avail:
        report["ok"] = False
        report["warnings"].append("onnxruntime is not installed in this Python interpreter")
        return report

    target_provider = hw.provider
    opts = ort_session_options(target_provider, ort_module=ort_module)
    dml_guard_ok = (target_provider != "DmlExecutionProvider") or (not bool(opts.enable_mem_pattern))
    if not dml_guard_ok:
        report["ok"] = False
        report["warnings"].append("DirectML guardrail failed: enable_mem_pattern must be False")

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as tf:
            tf.write(build_minimal_identity_onnx_bytes(4))
            tmp_path = tf.name

        t0 = time.perf_counter()
        sess, meta = create_ort_session(
            tmp_path,
            provider=target_provider,
            ort_module=ort_module,
            strict_gpu=False,
        )
        sample = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        out = np.asarray(sess.run(None, {"x": sample})[0], dtype=np.float32)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        numeric_ok = bool(np.allclose(out, sample, atol=1e-5))

        report["session_check"] = {
            "requested_provider": meta["requested_provider"],
            "effective_provider": meta["effective_provider"],
            "active_providers": meta["active_providers"],
            "fell_back_to_cpu": meta["fell_back_to_cpu"],
            "enable_mem_pattern": meta["enable_mem_pattern"],
            "numeric_ok": numeric_ok,
            "elapsed_ms": elapsed_ms,
        }
        if meta["fell_back_to_cpu"]:
            report["ok"] = False
            report["warnings"].append(
                f"Silent CPU fallback detected: requested {target_provider}, got {meta['active_providers']}"
            )
        if not numeric_ok:
            report["ok"] = False
            report["warnings"].append("Identity ONNX numeric verification failed")
    except Exception as exc:
        report["ok"] = False
        report["warnings"].append(f"ONNX session smoke test failed: {exc}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PhanesDB Local AI Tagger ONNX Self-Test")
    parser.add_argument("--verify-gpu", action="store_true", help="探测 GPU 并校验 ORT Provider 与 DirectML 护栏")
    parser.add_argument("--json", action="store_true", help="仅输出单行 JSON 报告")
    args = parser.parse_args(list(argv) if argv is not None else None)

    gpu_res = verify_gpu()
    summary: dict[str, Any] = {"ok": bool(gpu_res.get("ok")), "gpu": gpu_res}

    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
