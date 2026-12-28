"""零依赖 ONNX 连续 FP16 混合精度转换器、流式写盘与多探针数值一致性门禁。"""
from __future__ import annotations

import gc, json, logging, math, mmap, os, threading, time
from pathlib import Path
from typing import Any, Callable, Sequence
import numpy as np

logger = logging.getLogger(__name__)
CONVERTER_VERSION = "2"
MAX_ABS_DIFF_THRESHOLD, MEAN_ABS_DIFF_THRESHOLD, MIN_COSINE_SIM_THRESHOLD = 0.015, 0.002, 0.999
ACTIVE_REGION_THRESHOLD, TOP_K_CHECK = 0.35, 20
_FP16_MAX, _FP16_SUBNORMAL_FLOOR, _SAFE_MIN_NONZERO, _SMALL_CONST_MAX_NUMEL = 65504.0, 6e-5, 1e-4, 16
_DT_FLOAT, _DT_INT64, _DT_STRING, _DT_BOOL, _DT_FLOAT16 = 1, 7, 8, 9, 10
_ATTR_INT, _ATTR_TENSOR, _DATA_LOCATION_EXTERNAL = 2, 4, 1

_FP32_ONLY_OPS = frozenset({
    "Resize", "Upsample", "GridSample", "RoiAlign", "NonMaxSuppression", "TopK", "Range",
    "Loop", "If", "Scan", "OneHot", "ArrayFeatureExtractor", "ZipMap", "CumSum", "NonZero",
    "ScatterND", "ScatterElements", "Unique", "StringNormalizer", "CategoryMapper",
    "TreeEnsembleClassifier", "TreeEnsembleRegressor",
})
_TERMINAL_HEAD_OPS = frozenset({"Sigmoid", "Softmax", "LogSoftmax"})
_INT64_OUT_OPS = frozenset({"Shape", "Size", "ArgMax", "ArgMin", "NonZero"})
_BOOL_OUT_OPS = frozenset({"Equal", "Less", "LessOrEqual", "Greater", "GreaterOrEqual", "Not", "And", "Or", "Xor", "IsNaN", "IsInf"})
_SHAPE_PASSTHROUGH_OPS = frozenset({"Shape", "Size"})
_CMP_OPS = frozenset({"Equal", "Less", "LessOrEqual", "Greater", "GreaterOrEqual", "IsNaN", "IsInf"})
_LOCK = threading.Lock()
_FAILED_KEYS: set[tuple[str, int, int, str]] = set()
Field = tuple[int, int, Any]

def _enc_varint(val: int) -> bytes:
    if val < 0: val &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        b = val & 0x7F; val >>= 7
        out.append(b | 0x80 if val else b)
        if not val: return bytes(out)

def _varint_len(val: int) -> int:
    if val < 0: val &= 0xFFFFFFFFFFFFFFFF
    n = 1
    while val >= 0x80: val >>= 7; n += 1
    return n

def _dec_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    res = shift = 0; end = len(buf)
    while pos < end:
        b = buf[pos]; pos += 1; res |= (b & 0x7F) << shift
        if not (b & 0x80): return res, pos
        shift += 7
        if shift > 70: raise ValueError("Invalid protobuf varint")
    raise ValueError("Truncated protobuf varint")

def _parse_fields_mv(data: bytes | memoryview) -> list[Field]:
    mv = data if isinstance(data, memoryview) else memoryview(data)
    fields: list[Field] = []; pos, n = 0, len(mv)
    while pos < n:
        tag, pos = _dec_varint(mv, pos); fn, wt = tag >> 3, tag & 0x07
        if fn <= 0: raise ValueError(f"Invalid protobuf field number: {fn}")
        if wt == 0: val, pos = _dec_varint(mv, pos); fields.append((fn, 0, val))
        elif wt in (1, 5):
            end = pos + (8 if wt == 1 else 4)
            if end > n: raise ValueError("Truncated protobuf fixed field")
            fields.append((fn, wt, mv[pos:end])); pos = end
        elif wt == 2:
            ln, pos = _dec_varint(mv, pos); end = pos + ln
            if end > n: raise ValueError("Truncated protobuf bytes field")
            fields.append((fn, 2, mv[pos:end])); pos = end
        else: raise ValueError(f"Unsupported protobuf wire type: {wt}")
    return fields

def _parse_fields(data: bytes | memoryview) -> list[Field]:
    return [(f, w, bytes(v) if w in (1, 2, 5) else v) for f, w, v in _parse_fields_mv(data)]

def _ser_fields(fields: Sequence[Field]) -> bytes:
    out = bytearray()
    for fn, wt, val in fields:
        out.extend(_enc_varint((fn << 3) | wt))
        if wt == 0: out.extend(_enc_varint(int(val)))
        elif wt in (1, 5): out.extend(val)
        elif wt == 2: out.extend(_enc_varint(len(val))); out.extend(val)
        else: raise ValueError(f"Unsupported protobuf wire type: {wt}")
    return bytes(out)

def _field_len(fn: int, wt: int, val: Any) -> int:
    head = _varint_len((fn << 3) | wt)
    if wt == 0: return head + _varint_len(int(val))
    if wt in (1, 5): return head + len(val)
    if wt == 2: ln = len(val); return head + _varint_len(ln) + ln
    raise ValueError(f"Unsupported protobuf wire type: {wt}")

def _write_field(fh: Any, fn: int, wt: int, val: Any) -> None:
    fh.write(_enc_varint((fn << 3) | wt))
    if wt == 0: fh.write(_enc_varint(int(val)))
    elif wt in (1, 5): fh.write(val)
    elif wt == 2: fh.write(_enc_varint(len(val))); fh.write(val)
    else: raise ValueError(f"Unsupported protobuf wire type: {wt}")

def _get_str(fs: Sequence[Field], num: int) -> str:
    return next((bytes(v).decode("utf-8", "replace") for f, w, v in fs if f == num and w == 2), "")

def _get_int(fs: Sequence[Field], num: int, default: int = 0) -> int:
    return next((int(v) for f, w, v in fs if f == num and w == 0), default)

def _make_cast(inp: str, out: str, to_dt: int, name: str) -> bytes:
    attr = _ser_fields([(1, 2, b"to"), (3, 0, to_dt), (20, 0, _ATTR_INT)])
    return _ser_fields([(1, 2, inp.encode()), (2, 2, out.encode()), (3, 2, name.encode()), (4, 2, b"Cast"), (5, 2, attr)])

def _make_tensor_attr(name: str, dims: Sequence[int], a16_bytes: bytes) -> bytes:
    tf = _ser_fields([*((1, 0, int(d)) for d in dims), (2, 0, _DT_FLOAT16), (9, 2, a16_bytes)])
    return _ser_fields([(1, 2, name.encode()), (5, 2, tf), (20, 0, _ATTR_TENSOR)])

def _vi_elem_type(raw: bytes | memoryview) -> tuple[str, int]:
    vf = _parse_fields_mv(raw)
    tp = next((v for f, w, v in vf if f == 2 and w == 2), None)
    tt = next((v for f, w, v in _parse_fields_mv(tp) if f == 1 and w == 2), None) if tp is not None else None
    return _get_str(vf, 1), (_get_int(_parse_fields_mv(tt), 1, 0) if tt is not None else 0)

def _check_external(tf: Sequence[Field], label: str) -> None:
    if _get_int(tf, 14, 0) == _DATA_LOCATION_EXTERNAL:
        raise ValueError(f"External tensor data (data_location=1) not supported: {label}")

def _raw_float_view(tf: Sequence[Field]) -> np.ndarray | None:
    if _get_int(tf, 2, 0) != _DT_FLOAT: return None
    raw_chunks = [v for f, w, v in tf if f == 9 and w == 2]
    if raw_chunks:
        buf = raw_chunks[0] if len(raw_chunks) == 1 else b"".join(bytes(c) for c in raw_chunks)
        return np.frombuffer(buf, dtype="<f4") if buf and len(buf) % 4 == 0 else None
    f_chunks = [bytes(v) for f, w, v in tf if f == 4 and w in (2, 5)]
    joined = b"".join(f_chunks) if f_chunks else b""
    return np.frombuffer(joined, dtype="<f4") if joined and len(joined) % 4 == 0 else None

def _inspect_f16_array(arr: np.ndarray | None, label: str) -> tuple[bool, int]:
    if arr is None or arr.size == 0: return False, 0
    if arr.size <= _SMALL_CONST_MAX_NUMEL:
        if bool(np.isnan(arr).any()): raise ValueError(f"Float tensor contains NaN: {label}")
        return (True, int(arr.size)) if bool(np.all(np.isfinite(arr))) else (False, 0)
    amin, amax = float(arr.min()), float(arr.max())
    if math.isnan(amin) or math.isnan(amax): raise ValueError(f"Weight tensor contains NaN: {label}")
    return (False, 0) if (not (math.isfinite(amin) and math.isfinite(amax)) or max(abs(amin), abs(amax)) > _FP16_MAX) else (True, int(arr.size))

def _convert_f32_to_f16_bytes(arr: np.ndarray, label: str) -> bytes:
    if arr.size <= _SMALL_CONST_MAX_NUMEL:
        if bool(np.isnan(arr).any()): raise ValueError(f"Float tensor contains NaN: {label}")
        out = arr.astype(np.float32, copy=True); abs_o = np.abs(out)
        sub = (abs_o > 0.0) & (abs_o < _FP16_SUBNORMAL_FLOOR)
        if bool(np.any(sub)): out[sub] = np.copysign(_SAFE_MIN_NONZERO, out[sub])
        over = abs_o > _FP16_MAX
        if bool(np.any(over)): out[over] = np.copysign(_FP16_MAX, out[over])
        a16 = out.astype("<f2")
    else: a16 = arr.astype("<f2")
    if not bool(np.all(np.isfinite(a16))): raise ValueError(f"FP16 conversion produced non-finite value: {label}")
    return a16.tobytes()

def _plan_init16(tf: Sequence[Field], numel: int, rename: str | None = None) -> tuple[list[Field], int]:
    skip = (2, 4, 9, 8) if rename is not None else (2, 4, 9)
    kept = [(f, w, v) for f, w, v in tf if f not in skip]
    if rename is not None: kept.append((8, 2, rename.encode()))
    dl = numel * 2
    tlen = sum(_field_len(f, w, v) for f, w, v in kept) + _varint_len((2 << 3) | 0) + _varint_len(_DT_FLOAT16) + _varint_len((9 << 3) | 2) + _varint_len(dl) + dl
    return kept, tlen

def _write_tensor_f16(fh: Any, kept: Sequence[Field], tf: Sequence[Field], label: str) -> None:
    arr = _raw_float_view(tf)
    if arr is None: raise ValueError(f"Missing float data while streaming initializer: {label}")
    for f, w, v in kept: _write_field(fh, f, w, v)
    _write_field(fh, 2, 0, _DT_FLOAT16); _write_field(fh, 9, 2, _convert_f32_to_f16_bytes(arr, label))

def _scan_subgraphs(nfields: Sequence[Field]) -> None:
    for fn, wt, val in nfields:
        if fn != 5 or wt != 2: continue
        af = _parse_fields_mv(val)
        for afn, awt, aval in af:
            if awt != 2: continue
            if afn in (5, 10):
                tf = _parse_fields_mv(aval); _check_external(tf, _get_str(tf, 8) or _get_str(af, 1))
            elif afn in (6, 11):
                for gf, gw, gv in _parse_fields_mv(aval):
                    if gf == 5 and gw == 2: tf = _parse_fields_mv(gv); _check_external(tf, _get_str(tf, 8))
                    elif gf == 1 and gw == 2: _scan_subgraphs(_parse_fields_mv(gv))

def _parse_node(raw: memoryview, idx: int) -> dict[str, Any]:
    fs = _parse_fields_mv(raw); _scan_subgraphs(fs)
    attrs = {n: af for f, w, v in fs if f == 5 and w == 2 for af in [_parse_fields_mv(v)] if (n := _get_str(af, 1))}
    return {
        "idx": idx, "fields": fs, "attrs": attrs,
        "inputs": [bytes(v).decode("utf-8", "replace") for f, w, v in fs if f == 1 and w == 2],
        "outputs": [bytes(v).decode("utf-8", "replace") for f, w, v in fs if f == 2 and w == 2],
        "name": _get_str(fs, 3), "op_type": _get_str(fs, 4), "domain": _get_str(fs, 7),
    }

def _topo_sort(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prod = {o: i for i, n in enumerate(nodes) for o in n["outputs"] if o}
    indeg, adj = [0] * len(nodes), [[] for _ in nodes]
    for i, n in enumerate(nodes):
        for p in {prod[x] for x in n["inputs"] if x in prod and prod[x] != i}:
            adj[p].append(i); indeg[i] += 1
    q = [i for i, d in enumerate(indeg) if d == 0]
    for cur in q:
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0: q.append(nxt)
    return [nodes[i] for i in q] if len(q) == len(nodes) else nodes

def _const_info(node: dict[str, Any]) -> tuple[int, np.ndarray | None, tuple[int, ...]]:
    attrs = node["attrs"]
    tval = next((v for f, w, v in attrs.get("value", []) if f == 5 and w == 2), None)
    if tval is not None:
        tf = _parse_fields_mv(tval); dt = _get_int(tf, 2, 0)
        return dt, (_raw_float_view(tf) if dt == _DT_FLOAT else None), tuple(int(v) for f, w, v in tf if f == 1 and w == 0)
    if "value_float" in attrs:
        raw = next((v for f, w, v in attrs["value_float"] if f == 2 and w == 5), None)
        return _DT_FLOAT, (np.frombuffer(bytes(raw), dtype="<f4") if raw is not None and len(raw) == 4 else None), ()
    if "value_floats" in attrs:
        joined = b"".join(bytes(v) for f, w, v in attrs["value_floats"] if f == 7 and w in (2, 5))
        arr = np.frombuffer(joined, dtype="<f4") if joined and len(joined) % 4 == 0 else None
        return _DT_FLOAT, arr, ((int(arr.size),) if arr is not None else ())
    if "value_int" in attrs or "value_ints" in attrs: return _DT_INT64, None, ()
    return (_DT_STRING if ("value_string" in attrs or "value_strings" in attrs) else 0), None, ()

def _infer_out_dtypes(n: dict[str, Any], dt: dict[str, int], vi: dict[str, int]) -> None:
    op, ins, outs, attrs = n["op_type"], n["inputs"], n["outputs"], n["attrs"]
    dt0 = dt.get(ins[0], 0) if ins and ins[0] else 0
    if op == "Constant" and outs and outs[0]: dt[outs[0]] = _const_info(n)[0] or vi.get(outs[0], 0)
    elif op == "Cast" and outs and outs[0]: dt[outs[0]] = _get_int(attrs.get("to", []), 3, 0) or vi.get(outs[0], 0)
    elif op == "ConstantOfShape" and outs and outs[0]:
        tv = next((v for f, w, v in attrs.get("value", []) if f == 5 and w == 2), None)
        dt[outs[0]] = _get_int(_parse_fields_mv(tv), 2, _DT_FLOAT) if tv is not None else _DT_FLOAT
    elif op in _INT64_OUT_OPS: dt.update({o: _DT_INT64 for o in outs if o})
    elif op in _BOOL_OUT_OPS: dt.update({o: _DT_BOOL for o in outs if o})
    elif op in ("TopK", "MaxPool", "Dropout"):
        if outs and outs[0]: dt[outs[0]] = dt0 or vi.get(outs[0], 0)
        if len(outs) > 1 and outs[1]: dt[outs[1]] = _DT_BOOL if op == "Dropout" else _DT_INT64
    elif op == "Where" and outs and outs[0]:
        dt[outs[0]] = next((dt[ins[i]] for i in (1, 2) if i < len(ins) and dt.get(ins[i])), vi.get(outs[0], 0))
    elif op == "OneHot" and outs and outs[0]:
        dt[outs[0]] = (dt.get(ins[2], 0) if len(ins) > 2 else 0) or vi.get(outs[0], 0)
    else:
        for i, o in enumerate(outs):
            if o: dt[o] = (dt0 if i == 0 or op == "Split" else vi.get(o, dt0)) or vi.get(o, 0)

def _cos_attr_info(node: dict[str, Any]) -> tuple[bool, tuple[int, ...], bytes | None]:
    tv = next((v for f, w, v in node["attrs"].get("value", []) if f == 5 and w == 2), None)
    if tv is None: return True, (1,), np.array([0.0], dtype="<f2").tobytes()
    tf = _parse_fields_mv(tv)
    if _get_int(tf, 2, 0) != _DT_FLOAT: return False, (), None
    arr = _raw_float_view(tf); ok, _ = _inspect_f16_array(arr, node["name"] or "ConstantOfShape")
    dims = tuple(int(v) for f, w, v in tf if f == 1 and w == 0)
    return (True, dims, _convert_f32_to_f16_bytes(arr, node["name"] or "ConstantOfShape")) if (ok and arr is not None) else (False, (), None)


def _convert_from_buffer(mv: memoryview, dst: Path, t0: float) -> dict[str, Any]:
    mfields = _parse_fields_mv(mv)
    max_opset = max((_get_int(of, 2, 0) for fn, wt, val in mfields if fn == 8 and wt == 2
                     for of in [_parse_fields_mv(val)] if _get_str(of, 1) in ("", "ai.onnx")), default=0)
    if max_opset < 6: raise ValueError(f"ONNX opset {max_opset} < 6 does not support FP16 Cast")
    gidx = next((i for i, (f, w, _) in enumerate(mfields) if f == 7 and w == 2), -1)
    if gidx < 0: raise ValueError("ONNX ModelProto missing graph")
    gfields = _parse_fields_mv(mfields[gidx][2])
    for fn, wt, val in gfields:
        if fn == 6 and wt == 2: _check_external(_parse_fields_mv(val), "sparse_initializer")

    dtypes, vi_types, out_names, used = {}, {}, set(), set()
    for fn, wt, val in gfields:
        if wt == 2 and fn in (11, 12, 13):
            name, dt = _vi_elem_type(val)
            if not name: continue
            (dtypes if fn == 11 else vi_types)[name] = dt
            if fn == 12: out_names.add(name)
            if fn in (11, 12): used.add(name)

    raw_inits: list[tuple[str, list[Field], bool, int]] = []
    init_meta: dict[str, tuple[bool, int]] = {}
    for fn, wt, val in gfields:
        if fn == 5 and wt == 2:
            tf = _parse_fields_mv(val); name = _get_str(tf, 8); _check_external(tf, name)
            arr = _raw_float_view(tf); safe, numel = _inspect_f16_array(arr, name) if arr is not None else (False, 0)
            raw_inits.append((name, tf, safe, numel))
            if name: dtypes[name] = _get_int(tf, 2, 0); init_meta[name] = (safe, numel); used.add(name)

    raw_nodes = [_parse_node(val, i) for i, (fn, wt, val) in enumerate(gfields) if fn == 1 and wt == 2]
    for n in raw_nodes: used.update(x for x in (n["name"], *n["inputs"], *n["outputs"]) if x)
    nodes = _topo_sort(raw_nodes)

    consumers: dict[str, list[int]] = {}
    for n in nodes:
        for t in n["inputs"]:
            if t: consumers.setdefault(t, []).append(n["idx"])

    const_meta: dict[str, tuple[bool, tuple[int, ...], np.ndarray | None]] = {}
    for n in nodes:
        if n["op_type"] == "Constant" and n["outputs"] and n["outputs"][0]:
            out0 = n["outputs"][0]; cdt, arr, dims = _const_info(n)
            if cdt == _DT_FLOAT and arr is not None:
                safe, _ = _inspect_f16_array(arr, out0); const_meta[out0] = (safe, dims, arr if safe else None)
            elif cdt == _DT_FLOAT: const_meta[out0] = (False, (), None)

    is_c = lambda t: t in init_meta or t in const_meta
    is_safe_c = lambda t: (init_meta[t][0] if t in init_meta else const_meta[t][0]) if is_c(t) else False

    # Pass 1: 前向类型追踪 + 连续 FP16 机身决策（保留末端 Sigmoid/Softmax/LogSoftmax 输出头为 FP32）
    for n in nodes: _infer_out_dtypes(n, dtypes, vi_types)
    cos_payload: dict[int, tuple[tuple[int, ...], bytes]] = {}
    fp32_only_node: dict[int, bool] = {}
    for n in nodes:
        idx, op, outs = n["idx"], n["op_type"], n["outputs"]
        f_ins = [t for t in n["inputs"] if t and dtypes.get(t, 0) == _DT_FLOAT]
        non_empty_outs = [o for o in outs if o]
        is_term = op in _TERMINAL_HEAD_OPS and bool(non_empty_outs) and all(o in out_names for o in non_empty_outs)
        bad_cos = False
        if op == "ConstantOfShape":
            ok, dims, a16_b = _cos_attr_info(n)
            if ok and a16_b is not None: cos_payload[idx] = (dims, a16_b)
            else: bad_cos = True
        unsafe = any(is_c(t) and not is_safe_c(t) for t in f_ins)
        fp32_only_node[idx] = (n["domain"] not in ("", "ai.onnx")) or (op in _FP32_ONLY_OPS) or is_term or unsafe or bad_cos

    tensor_fp16: dict[str, bool] = {}; node_fp16: dict[int, bool] = {}
    retarget_casts: set[int] = set(); fp16_cos_nodes: set[int] = set()
    fp16_ops = fp32_ops = 0
    for n in nodes:
        idx, op, ins, outs = n["idx"], n["op_type"], n["inputs"], n["outputs"]
        f_ins = [t for t in ins if t and dtypes.get(t, 0) == _DT_FLOAT]
        act_ins = [t for t in f_ins if not is_c(t)]
        out0 = outs[0] if outs else ""
        if op == "Constant": use = False
        elif op == "Cast":
            if _get_int(n["attrs"].get("to", []), 3, 0) == _DT_FLOAT:
                c_list = consumers.get(out0, [])
                use = bool(not fp32_only_node[idx] and out0 and out0 not in out_names and c_list and all(not fp32_only_node[c] for c in c_list))
                if use: retarget_casts.add(idx)
            else:
                use = bool(not fp32_only_node[idx] and act_ins and all(tensor_fp16.get(t, False) for t in act_ins))
        elif op == "ConstantOfShape":
            c_list = consumers.get(out0, [])
            use = bool(not fp32_only_node[idx] and out0 and out0 not in out_names and c_list and all(not fp32_only_node[c] for c in c_list))
            if use: fp16_cos_nodes.add(idx)
        elif op in _SHAPE_PASSTHROUGH_OPS: use = bool(f_ins and tensor_fp16.get(f_ins[0], False))
        elif op in _CMP_OPS: use = bool(not fp32_only_node[idx] and f_ins and (not act_ins or all(tensor_fp16.get(t, False) for t in act_ins)))
        elif op in ("ArgMax", "ArgMin"): use = bool(not fp32_only_node[idx] and f_ins and all(tensor_fp16.get(t, False) for t in act_ins))
        else: use = bool(not fp32_only_node[idx] and f_ins)
        node_fp16[idx] = use
        if op != "Constant": fp16_ops += int(use); fp32_ops += int(not use)
        for o in outs:
            if o: tensor_fp16[o] = bool(use and dtypes.get(o, 0) == _DT_FLOAT)
    if fp16_ops == 0: raise ValueError("No eligible FP16 operators found; keeping FP32 model")

    cnt = 0
    def _fresh(base: str) -> str:
        nonlocal cnt
        cand = base
        while cand in used: cnt += 1; cand = f"{base}_{cnt}"
        used.add(cand); return cand

    def _partition_consts(keys: Sequence[tuple[str, bool]]) -> tuple[set[str], dict[str, str]]:
        in_place: set[str] = set(); cloned: dict[str, str] = {}
        for k, ok in keys:
            if not ok: continue
            cs = consumers.get(k, [])
            u16 = any(node_fp16.get(c, False) for c in cs)
            u32 = (k in out_names) or any(not node_fp16.get(c, False) for c in cs)
            if u16 and not u32: in_place.add(k)
            elif u16 and u32: cloned[k] = _fresh(f"{k}__fp16")
        return in_place, cloned

    conv_inits, cloned_inits = _partition_consts([(k, ok and n > 0) for k, (ok, n) in init_meta.items()])
    conv_consts, cloned_consts = _partition_consts([(k, ok and a is not None) for k, (ok, _d, a) in const_meta.items()])

    # Pass 2: 无重名/最小 Cast 发射节点
    fp16_alias = {k: k for k in conv_inits}; fp16_alias.update(cloned_inits); fp16_alias.update(cloned_consts)
    fp32_alias = {k: k for k, dt in dtypes.items() if dt == _DT_FLOAT and k not in conv_inits and k not in conv_consts and not tensor_fp16.get(k, False)}
    emitted: list[bytes] = []; pending_out: list[tuple[str, str]] = []; cast_count = 0

    def _alias(t: str, want16: bool) -> str:
        nonlocal cast_count
        dm, sm = (fp16_alias, fp32_alias) if want16 else (fp32_alias, fp16_alias)
        if t in dm: return dm[t]
        out_n = t if (not want16 and t in out_names) else _fresh(f"{t}__{'fp16' if want16 else 'fp32'}")
        emitted.append(_make_cast(sm.get(t, t), out_n, _DT_FLOAT16 if want16 else _DT_FLOAT, _fresh(f"cast_{'16' if want16 else '32'}_{t}")))
        cast_count += 1; dm[t] = out_n; return out_n

    for n in nodes:
        idx, op, use = n["idx"], n["op_type"], node_fp16[n["idx"]]
        out0 = n["outputs"][0] if n["outputs"] else ""
        if op == "Constant":
            if out0 in conv_consts:
                _ok, dims, arr = const_meta[out0]; assert arr is not None
                nf = [(fn, wt, val) for fn, wt, val in n["fields"] if not (fn == 5 and wt == 2 and _get_str(_parse_fields_mv(val), 1) in ("value", "value_float", "value_floats"))]
                nf.append((5, 2, _make_tensor_attr("value", dims, _convert_f32_to_f16_bytes(arr, out0))))
                fp16_alias[out0] = out0; emitted.append(_ser_fields(nf))
            else:
                if dtypes.get(out0, 0) == _DT_FLOAT: fp32_alias[out0] = out0
                emitted.append(_ser_fields(n["fields"]))
            continue
        if op == "Cast": cast_count += 1
        new_ins = [t if (not t or dtypes.get(t, 0) != _DT_FLOAT) else _alias(t, use) for t in n["inputs"]]
        new_outs: list[str] = []
        for o in n["outputs"]:
            if not o or dtypes.get(o, 0) != _DT_FLOAT: new_outs.append(o)
            elif use:
                nm = _fresh(f"{o}__fp16") if o in out_names else o
                if o in out_names: pending_out.append((o, nm))
                fp16_alias[o] = nm; new_outs.append(nm)
            else: fp32_alias[o] = o; new_outs.append(o)
        nf = []; ii = oi = 0; has_cos_val = False
        for fn, wt, val in n["fields"]:
            if fn == 1 and wt == 2: nf.append((1, 2, new_ins[ii].encode())); ii += 1
            elif fn == 2 and wt == 2: nf.append((2, 2, new_outs[oi].encode())); oi += 1
            elif fn == 5 and wt == 2 and idx in retarget_casts:
                af = _parse_fields_mv(val)
                nf.append((5, 2, _ser_fields([(3, 0, _DT_FLOAT16) if (f == 3 and w == 0) else (f, w, v) for f, w, v in af]) if _get_str(af, 1) == "to" else val))
            elif fn == 5 and wt == 2 and idx in fp16_cos_nodes and _get_str(_parse_fields_mv(val), 1) == "value":
                dims, a16_b = cos_payload[idx]; nf.append((5, 2, _make_tensor_attr("value", dims, a16_b))); has_cos_val = True
            else: nf.append((fn, wt, val))
        if idx in fp16_cos_nodes and not has_cos_val:
            dims, a16_b = cos_payload[idx]; nf.append((5, 2, _make_tensor_attr("value", dims, a16_b)))
        emitted.append(_ser_fields(nf))

    for oname, internal in pending_out:
        if oname not in fp32_alias:
            emitted.append(_make_cast(internal, oname, _DT_FLOAT, _fresh(f"cast_out32_{oname}")))
            cast_count += 1; fp32_alias[oname] = oname

    cloned_const_inits = [
        _ser_fields([*((1, 0, int(d)) for d in const_meta[k][1]), (2, 0, _DT_FLOAT16), (8, 2, cn.encode()), (9, 2, _convert_f32_to_f16_bytes(const_meta[k][2], cn))])  # type: ignore[arg-type]
        for k, cn in cloned_consts.items()
    ]

    # 计算 GraphProto 总字节数并流式顺序写盘（零大权重中间拷贝）
    g_plan: list[tuple[str, Any]] = []; ic = 0; inserted = False; graph_len = 0
    tag_node, tag_init = _enc_varint((1 << 3) | 2), _enc_varint((5 << 3) | 2)
    nodes_len = sum(len(tag_node) + _varint_len(len(nb)) + len(nb) for nb in emitted)
    for fn, wt, val in gfields:
        if fn == 1 and wt == 2:
            if not inserted: graph_len += nodes_len; g_plan.append(("nodes", emitted)); inserted = True
        elif fn == 5 and wt == 2:
            tname, tf, _ok, numel = raw_inits[ic]; ic += 1
            if tname in conv_inits:
                kept, tlen = _plan_init16(tf, numel)
                graph_len += len(tag_init) + _varint_len(tlen) + tlen; g_plan.append(("init16", (tname, kept, tf, tlen)))
            else:
                graph_len += _field_len(fn, wt, val); g_plan.append(("raw", (fn, wt, val)))
                if tname in cloned_inits:
                    cn = cloned_inits[tname]; ck, cl = _plan_init16(tf, numel, rename=cn)
                    graph_len += len(tag_init) + _varint_len(cl) + cl; g_plan.append(("init16", (cn, ck, tf, cl)))
        elif fn != 13:
            graph_len += _field_len(fn, wt, val); g_plan.append(("raw", (fn, wt, val)))
    if not inserted: graph_len += nodes_len; g_plan.append(("nodes", emitted))
    for cb in cloned_const_inits: graph_len += len(tag_init) + _varint_len(len(cb)) + len(cb)
    g_plan.append(("raw_inits", cloned_const_inits))

    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, "wb") as fh:
        for i, (fn, wt, val) in enumerate(mfields):
            if i != gidx: _write_field(fh, fn, wt, val); continue
            fh.write(_enc_varint((7 << 3) | 2)); fh.write(_enc_varint(graph_len))
            for kind, payload in g_plan:
                if kind == "nodes":
                    for nb in payload: _write_field(fh, 1, 2, nb)
                elif kind == "init16":
                    label, kept, tf, tlen = payload
                    fh.write(tag_init); fh.write(_enc_varint(tlen)); _write_tensor_f16(fh, kept, tf, label)
                elif kind == "raw_inits":
                    for cb in payload: _write_field(fh, 5, 2, cb)
                else: _write_field(fh, *payload)

    return {
        "fp16_op_count": fp16_ops, "fp32_op_count": fp32_ops,
        "converted_initializers": len(conv_inits) + len(cloned_inits),
        "cast_node_count": cast_count, "convert_sec": round(time.perf_counter() - t0, 4),
    }


def convert_onnx_file_to_fp16(src_path: str | Path, dst_path: str | Path) -> dict[str, Any]:
    """将 ONNX 模型转换为连续 FP16 机身混合精度（mmap 零拷贝 + 流式写盘）。"""
    t0 = time.perf_counter(); src, dst = Path(src_path), Path(dst_path)
    with open(src, "rb") as sf:
        if os.fstat(sf.fileno()).st_size <= 0: raise ValueError(f"Empty ONNX file: {src}")
        with mmap.mmap(sf.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            mv = memoryview(mm)
            try: return _convert_from_buffer(mv, dst, t0)
            finally: mv.release()

def _resolve_shape(raw: Sequence[Any] | None, fb: tuple[int, ...]) -> tuple[int, ...]:
    if not raw: return tuple(max(1, int(d)) for d in fb)
    return tuple(d if (isinstance(d, int) and d > 0) else (1 if i == 0 else (int(fb[i]) if i < len(fb) and fb[i] > 0 else 1)) for i, d in enumerate(raw))

def _ort_np_dtype(ort_type: str) -> np.dtype[Any]:
    t = str(ort_type or "").lower()
    return next((np.dtype(dt) for k, dt in (("float16", np.float16), ("int64", np.int64), ("int32", np.int32), ("bool", np.bool_)) if k in t), np.dtype(np.float32))

def _build_probes_hwc(h: int, w: int, c: int) -> list[np.ndarray]:
    yy, xx = np.linspace(0.0, 1.0, max(1, h), dtype=np.float32)[:, None], np.linspace(0.0, 1.0, max(1, w), dtype=np.float32)[None, :]
    p1 = np.stack([(0.5 + 0.5 * np.sin(2.0 * np.pi * (xx * (1 + ch) + yy * (2 + 0.5 * ch)))) * 200.0 + 30.0 for ch in range(c)], axis=-1)
    p1[((np.arange(h)[:, None] % max(2, h // 8)) == 0) | ((np.arange(w)[None, :] % max(2, w // 8)) == 0), :] = 12.0
    bh, bw = max(1, h // 8), max(1, w // 8)
    blk = np.random.default_rng(20260401).uniform(0.0, 255.0, size=(bh, bw, c)).astype(np.float32)
    p2 = np.repeat(np.repeat(blk, max(1, (h + bh - 1) // bh), 0), max(1, (w + bw - 1) // bw), 1)[:h, :w, :c]
    p3 = np.full((h, w, c), 255.0, dtype=np.float32)
    y0, y1, x0, x1 = h // 6, max(h // 6 + 1, h - h // 6), w // 6, max(w // 6 + 1, w - w // 6)
    p3[y0:y1, x0:x1, :] = 18.0
    if c >= 3: p3[y0:(y0 + y1) // 2, x0:(x0 + x1) // 2, 0] = 220.0; p3[(y0 + y1) // 2:y1, (x0 + x1) // 2:x1, 2] = 210.0
    return [np.clip(p, 0.0, 255.0) for p in (p1, p2, p3)]

def _build_feeds(session: Any, fb: tuple[int, ...]) -> list[dict[str, np.ndarray]]:
    feeds: list[dict[str, np.ndarray]] = [{}, {}, {}]
    for inp in session.get_inputs():
        name, shape, dt = str(inp.name), _resolve_shape(getattr(inp, "shape", None), fb), _ort_np_dtype(getattr(inp, "type", "tensor(float)"))
        if np.issubdtype(dt, np.floating) and len(shape) == 4:
            nhwc = shape[3] in (1, 3, 4) and shape[1] not in (1, 3, 4)
            probes = _build_probes_hwc(shape[1], shape[2], shape[3]) if nhwc else [np.transpose(p, (2, 0, 1)) for p in _build_probes_hwc(shape[2], shape[3], shape[1])]
            for i in range(3): feeds[i][name] = np.broadcast_to(probes[i][None, ...], shape).astype(dt, copy=True)
        elif np.issubdtype(dt, np.floating):
            rng = np.random.default_rng(1337)
            for i in range(3): feeds[i][name] = (rng.uniform(-1.0, 1.0, size=shape).astype(np.float32) * (i + 1)).astype(dt, copy=False)
        else:
            for i in range(3): feeds[i][name] = np.zeros(shape, dtype=dt)
    return feeds

def _default_factory(path: str, providers: Sequence[str]) -> Any:
    from .runtime import create_ort_session
    return create_ort_session(path, provider=str(providers[0]) if providers else "CPUExecutionProvider")[0]

def _verify_fp16_core(
    fp32_path: str | Path, fp16_path: str | Path, *, providers: Sequence[str],
    session_factory: Callable[[str], Any] | None = None, ref_session_factory: Callable[[str], Any] | None = None,
    input_shape_fallback: tuple[int, ...] = (1, 448, 448, 3), keep_fp16_session: bool = False,
) -> tuple[dict[str, Any], Any | None]:
    t0 = time.perf_counter()
    make_ref = ref_session_factory or (session_factory if session_factory is not None else (lambda p: _default_factory(p, ["CPUExecutionProvider"])))
    make_16 = session_factory or (lambda p: _default_factory(p, providers))
    ref_sess = make_ref(str(fp32_path))
    try:
        feeds = _build_feeds(ref_sess, input_shape_fallback)
        o32 = [[np.asarray(o, dtype=np.float32).copy() for o in ref_sess.run(None, f)] for f in feeds]
    finally: del ref_sess; gc.collect()
    sess16 = make_16(str(fp16_path)); keep = False
    try:
        o16 = [[np.asarray(o, dtype=np.float32).copy() for o in sess16.run(None, f)] for f in feeds]
        w_max, w_mean, min_cos = 0.0, 0.0, 1.0
        for pi, (l32, l16) in enumerate(zip(o32, o16)):
            if len(l32) != len(l16): raise ValueError(f"Probe {pi} output count mismatch")
            for p32, p16 in zip(l32, l16):
                if p16.shape != p32.shape or not (np.all(np.isfinite(p16)) and np.all(np.isfinite(p32))):
                    raise ValueError(f"Probe {pi} shape mismatch or non-finite output")
                diff = np.abs(p16 - p32); md, ad = (float(diff.max()), float(diff.mean())) if diff.size else (0.0, 0.0)
                w_max, w_mean = max(w_max, md), max(w_mean, ad)
                if md > MAX_ABS_DIFF_THRESHOLD or ad > MEAN_ABS_DIFF_THRESHOLD:
                    raise ValueError(f"Probe {pi} diff exceeded: max={md:.6f}, mean={ad:.6f}")
                f32, f16 = p32.ravel(), p16.ravel(); n32 = float(np.linalg.norm(f32))
                if n32 > 1e-6:
                    n16 = float(np.linalg.norm(f16)); cos = float(np.dot(f32, f16) / (n32 * n16)) if n16 > 0.0 else 0.0
                    min_cos = min(min_cos, cos)
                    if cos < MIN_COSINE_SIM_THRESHOLD: raise ValueError(f"Probe {pi} cosine_sim {cos:.6f} < {MIN_COSINE_SIM_THRESHOLD}")
                if f32.size:
                    k = min(TOP_K_CHECK, f32.size); ti = np.argpartition(f32, -k)[-k:]; act = f32 >= ACTIVE_REGION_THRESHOLD
                    if float(np.max(np.abs(f16[ti] - f32[ti]))) > MAX_ABS_DIFF_THRESHOLD: raise ValueError(f"Probe {pi} top-k diff exceeded")
                    if np.any(act) and float(np.max(np.abs(f16[act] - f32[act]))) > MAX_ABS_DIFF_THRESHOLD: raise ValueError(f"Probe {pi} active diff exceeded")
        stats = {"max_abs_diff": w_max, "mean_abs_diff": w_mean, "min_cosine_sim": min_cos, "verify_sec": round(time.perf_counter() - t0, 4)}
        keep = bool(keep_fp16_session)
        return stats, (sess16 if keep else None)
    finally:
        if not keep: del sess16; gc.collect()

def verify_fp16_equivalence(
    fp32_path: str | Path, fp16_path: str | Path, *, providers: Sequence[str],
    session_factory: Callable[[str], Any] | None = None, ref_session_factory: Callable[[str], Any] | None = None,
    input_shape_fallback: tuple[int, ...] = (1, 448, 448, 3),
) -> dict[str, Any]:
    """用 3 组确定性探针校验 FP16/FP32 等价性（默认 CPU 基准，先释放 FP32 防显存峰值）。"""
    return _verify_fp16_core(
        fp32_path, fp16_path, providers=providers, session_factory=session_factory,
        ref_session_factory=ref_session_factory, input_shape_fallback=input_shape_fallback, keep_fp16_session=False,
    )[0]

def _is_meta_valid(meta: dict[str, Any], st: os.stat_result, prov: str) -> bool:
    return (
        meta.get("source_size") == st.st_size and meta.get("source_mtime_ns") == st.st_mtime_ns
        and meta.get("converter_version") == CONVERTER_VERSION and meta.get("verified_provider") == prov
        and int(meta.get("fp16_op_count", 0)) > 0 and float(meta.get("max_abs_diff", 1.0)) <= MAX_ABS_DIFF_THRESHOLD
        and float(meta.get("mean_abs_diff", 1.0)) <= MEAN_ABS_DIFF_THRESHOLD and float(meta.get("min_cosine_sim", 0.0)) >= MIN_COSINE_SIM_THRESHOLD
    )

def prepare_fp16_session(
    model_path: str | Path, *, providers: Sequence[str],
    session_factory: Callable[[str], Any] | None = None, ref_session_factory: Callable[[str], Any] | None = None,
    input_shape_fallback: tuple[int, ...] = (1, 448, 448, 3),
) -> tuple[Path, Any] | None:
    """准备经校验的 *.fp16.onnx；首次构建直接返回已验证会话供复用（零二次编译）。"""
    src = Path(model_path)
    if not src.is_file(): return None
    prov, st = str(providers[0]) if providers else "CPUExecutionProvider", src.stat()
    fkey = (os.path.normcase(os.path.abspath(str(src))), st.st_size, st.st_mtime_ns, prov)
    dst, meta_p = src.with_name(f"{src.stem}.fp16.onnx"), src.with_name(f"{src.stem}.fp16.meta.json")
    tmp_m, tmp_j = src.with_name(f"{src.stem}.fp16.onnx.tmp"), src.with_name(f"{src.stem}.fp16.meta.json.tmp")
    with _LOCK:
        if fkey in _FAILED_KEYS: return None
        if dst.is_file() and meta_p.is_file() and dst.stat().st_size > 0:
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and _is_meta_valid(meta, st, prov): return dst, None
            except Exception: pass
        sess16: Any | None = None
        try:
            cs = convert_onnx_file_to_fp16(src, tmp_m)
            vs, sess16 = _verify_fp16_core(
                src, tmp_m, providers=providers, session_factory=session_factory,
                ref_session_factory=ref_session_factory, input_shape_fallback=input_shape_fallback, keep_fp16_session=True,
            )
            try: os.replace(tmp_m, dst)
            except PermissionError: sess16 = None; gc.collect(); os.replace(tmp_m, dst)
            meta = {
                "source_size": st.st_size, "source_mtime_ns": st.st_mtime_ns, "converter_version": CONVERTER_VERSION,
                "verified_provider": prov, **vs, "fp16_op_count": cs["fp16_op_count"], "fp32_op_count": cs["fp32_op_count"],
                "cast_node_count": cs["cast_node_count"], "convert_sec": cs["convert_sec"],
            }
            tmp_j.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_j, meta_p)
            logger.info(
                "FP16 ready for %s: convert=%.2fs verify=%.2fs casts=%d fp16_ops=%d fp32_ops=%d max_diff=%.6f mean_diff=%.6f min_cos=%.6f reused_session=%s",
                src.name, cs["convert_sec"], vs["verify_sec"], cs["cast_node_count"], cs["fp16_op_count"],
                cs["fp32_op_count"], vs["max_abs_diff"], vs["mean_abs_diff"], vs["min_cosine_sim"], sess16 is not None,
            )
            return dst, sess16
        except Exception as exc:
            sess16 = None; gc.collect()
            logger.warning("FP16 conversion/verification failed for %s (%s); falling back to FP32", src.name, exc)
            _FAILED_KEYS.add(fkey)
            for p in (tmp_m, tmp_j):
                try: p.unlink(missing_ok=True)
                except OSError: pass
            return None

def ensure_fp16_model(
    model_path: str | Path, *, providers: Sequence[str],
    session_factory: Callable[[str], Any] | None = None, ref_session_factory: Callable[[str], Any] | None = None,
    input_shape_fallback: tuple[int, ...] = (1, 448, 448, 3),
) -> Path | None:
    """向后兼容包装：确保同目录存在经校验的 *.fp16.onnx 并释放验证会话。"""
    res = prepare_fp16_session(
        model_path, providers=providers, session_factory=session_factory,
        ref_session_factory=ref_session_factory, input_shape_fallback=input_shape_fallback,
    )
    if res is None: return None
    fp16_path, sess16 = res
    if sess16 is not None: del sess16; gc.collect()
    return fp16_path
