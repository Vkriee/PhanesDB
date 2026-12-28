"""FP16 连续机身转换器、流式写盘、数值门禁、会话复用与运行时降级单测。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np
import onnxruntime as ort

from core.tagger.engines import fp16_convert as fc
from core.tagger.engines.tagger import OnnxTaggerEngine, TagLabelSpec
from core.tagger.models import ModelFileSpec, ModelProfile


# --- 测试用极简 ONNX Protobuf 构造器（零外部依赖） ---
def _vi_tensor(name: str, elem_type: int, dims: list[int]) -> bytes:
    shape_fields = [(1, 2, fc._ser_fields([(1, 0, d)])) for d in dims]
    tt = fc._ser_fields([(1, 0, elem_type), (2, 2, fc._ser_fields(shape_fields))])
    return fc._ser_fields([(1, 2, name.encode()), (2, 2, fc._ser_fields([(1, 2, tt)]))])


def _tensor_proto(name: str, arr: np.ndarray, data_type: int, *, external: bool = False) -> bytes:
    fields: list[tuple[int, int, object]] = [
        *((1, 0, int(d)) for d in arr.shape),
        (2, 0, data_type),
        (8, 2, name.encode()),
    ]
    if external:
        fields.append((14, 0, 1))
    else:
        fields.append((9, 2, arr.tobytes()))
    return fc._ser_fields(fields)


def _attr_int(name: str, val: int) -> bytes:
    return fc._ser_fields([(1, 2, name.encode()), (3, 0, val), (20, 0, 2)])


def _attr_ints(name: str, vals: list[int]) -> bytes:
    packed = b"".join(fc._enc_varint(v) for v in vals)
    return fc._ser_fields([(1, 2, name.encode()), (8, 2, packed), (20, 0, 7)])


def _attr_float(name: str, val: float) -> bytes:
    return fc._ser_fields([(1, 2, name.encode()), (2, 5, struct.pack("<f", val)), (20, 0, 1)])


def _attr_tensor(name: str, arr: np.ndarray, data_type: int) -> bytes:
    return fc._ser_fields([(1, 2, name.encode()), (5, 2, _tensor_proto("", arr, data_type)), (20, 0, 4)])


def _node(op: str, ins: list[str], outs: list[str], name: str, attrs: list[bytes] = ()) -> bytes:  # type: ignore[assignment]
    fields: list[tuple[int, int, object]] = [
        *((1, 2, i.encode()) for i in ins),
        *((2, 2, o.encode()) for o in outs),
        (3, 2, name.encode()),
        (4, 2, op.encode()),
        *((5, 2, a) for a in attrs),
    ]
    return fc._ser_fields(fields)


def _build_model_bytes(
    *,
    inputs: list[bytes],
    outputs: list[bytes],
    initializers: list[bytes],
    nodes: list[bytes],
    value_infos: list[bytes] = (),  # type: ignore[assignment]
    opset: int = 13,
) -> bytes:
    graph = fc._ser_fields([
        *((1, 2, n) for n in nodes),
        (2, 2, b"test_graph"),
        *((5, 2, init) for init in initializers),
        *((11, 2, vi) for vi in inputs),
        *((12, 2, vo) for vo in outputs),
        *((13, 2, v) for v in value_infos),
    ])
    opset_proto = fc._ser_fields([(1, 2, b""), (2, 0, opset)])
    return fc._ser_fields([
        (1, 0, 7),
        (2, 2, b"phanesdb-test"),
        (7, 2, graph),
        (8, 2, opset_proto),
        (14, 2, fc._ser_fields([(1, 2, b"k"), (2, 2, b"v")])),
    ])


def _build_eva02_like_onnx(path: Path, *, external: bool = False) -> None:
    """构建贴近 EVA02-Large 结构的合成 ONNX（Conv/MatMul/RoPE/SwiGLU/LN/Softmax/掩码-1e9/末端Sigmoid）。"""
    rng = np.random.default_rng(42)
    w_conv = (rng.normal(0.0, 0.008, size=(4, 3, 4, 4))).astype("<f4")
    b_conv = np.array([0.02, -0.015, 0.01, -0.02], dtype="<f4")
    reshape_shape = np.array([1, 16, 4], dtype="<i8")
    # 模拟 RoPE 相位（小范围保证 Sin/Cos 高精度）
    rope_phase = rng.uniform(-0.8, 0.8, size=(1, 16, 4)).astype("<f4")
    w_q = rng.normal(0.0, 0.12, size=(4, 4)).astype("<f4")
    w_k = rng.normal(0.0, 0.12, size=(4, 4)).astype("<f4")
    w_v = rng.normal(0.0, 0.12, size=(4, 4)).astype("<f4")
    b_qkv = rng.normal(0.0, 0.02, size=(4,)).astype("<f4")
    w_mlp1 = rng.normal(0.0, 0.15, size=(4, 4)).astype("<f4")
    w_mlp2 = rng.normal(0.0, 0.15, size=(4, 4)).astype("<f4")
    w_head = rng.normal(0.0, 0.25, size=(4, 4)).astype("<f4")
    two = np.array([2.0], dtype="<f4")
    eps = np.array([1e-6], dtype="<f4")
    mask_bias = np.array([-1e9], dtype="<f4")
    zero_f32 = np.array([0.0], dtype="<f4")
    # 构造 16x16 注意力掩码（对角保留 0，远端加 -1e9*0 或用 Where 安全生效）
    mask_cond = np.zeros((1, 16, 16), dtype=np.bool_)
    mask_cond[0, 0, -1] = True
    keepdims1 = _attr_int("keepdims", 1)
    axes_last = _attr_ints("axes", [-1])
    axes_seq = _attr_ints("axes", [1])

    nodes = [
        _node("Conv", ["x", "w_conv", "b_conv"], ["c_out"], "patch_embed", [_attr_ints("strides", [4, 4])]),
        _node("Transpose", ["c_out"], ["t_out"], "trans0", [_attr_ints("perm", [0, 2, 3, 1])]),
        _node("Reshape", ["t_out", "reshape_shape"], ["r_out"], "reshape0"),
        # RoPE: Sin/Cos 调制
        _node("Sin", ["rope_phase"], ["rope_sin"], "rope_sin_op"),
        _node("Cos", ["rope_phase"], ["rope_cos"], "rope_cos_op"),
        _node("Mul", ["r_out", "rope_cos"], ["q_cos"], "rope_mul_cos"),
        _node("Mul", ["r_out", "rope_sin"], ["q_sin"], "rope_mul_sin"),
        _node("Add", ["q_cos", "q_sin"], ["rope_out"], "rope_add"),
        # 拆解 LayerNorm（eps=1e-6）
        _node("ReduceMean", ["rope_out"], ["ln_mean"], "ln_rm1", [axes_last, keepdims1]),
        _node("Sub", ["rope_out", "ln_mean"], ["ln_diff"], "ln_sub"),
        _node("Pow", ["ln_diff", "two"], ["ln_sq"], "ln_pow"),
        _node("ReduceMean", ["ln_sq"], ["ln_var"], "ln_rm2", [axes_last, keepdims1]),
        _node("Add", ["ln_var", "eps"], ["ln_var_eps"], "ln_add_eps"),
        _node("Sqrt", ["ln_var_eps"], ["ln_std"], "ln_sqrt"),
        _node("Div", ["ln_diff", "ln_std"], ["ln_norm"], "ln_div"),
        # Attention + 掩码常量 -1e9 + Softmax
        _node("MatMul", ["ln_norm", "w_q"], ["q_raw"], "q_proj"),
        _node("Add", ["q_raw", "b_qkv"], ["q"], "q_bias"),
        _node("MatMul", ["ln_norm", "w_k"], ["k"], "k_proj"),
        _node("MatMul", ["ln_norm", "w_v"], ["v"], "v_proj"),
        _node("Transpose", ["k"], ["k_t"], "k_trans", [_attr_ints("perm", [0, 2, 1])]),
        _node("MatMul", ["q", "k_t"], ["attn_raw"], "attn_qk"),
        _node("Constant", [], ["mask_neg"], "mask_const", [_attr_tensor("value", mask_bias, fc._DT_FLOAT)]),
        _node("Where", ["mask_cond", "mask_neg", "zero_f32"], ["attn_mask"], "mask_where"),
        _node("Add", ["attn_raw", "attn_mask"], ["attn_masked"], "attn_add_mask"),
        _node("Softmax", ["attn_masked"], ["attn_w"], "attn_softmax", [_attr_int("axis", -1)]),
        _node("MatMul", ["attn_w", "v"], ["attn_out"], "attn_wv"),
        # SwiGLU: x * Sigmoid(x)
        _node("MatMul", ["attn_out", "w_mlp1"], ["mlp_h"], "mlp_fc1"),
        _node("Sigmoid", ["mlp_h"], ["mlp_sig"], "swiglu_sig"),
        _node("Mul", ["mlp_h", "mlp_sig"], ["mlp_act"], "swiglu_mul"),
        _node("MatMul", ["mlp_act", "w_mlp2"], ["mlp_out"], "mlp_fc2"),
        _node("Add", ["ln_norm", "mlp_out"], ["block_out"], "residual"),
        # Pooling + Head + 末端输出 Sigmoid（必须保留 FP32！）
        _node("ReduceMean", ["block_out"], ["pooled"], "pool", [axes_seq, _attr_int("keepdims", 0)]),
        _node("MatMul", ["pooled", "w_head"], ["logits"], "head_mm"),
        _node("Sigmoid", ["logits"], ["probs"], "head_sigmoid"),
    ]
    inits = [
        _tensor_proto("w_conv", w_conv, fc._DT_FLOAT, external=external),
        _tensor_proto("b_conv", b_conv, fc._DT_FLOAT),
        _tensor_proto("reshape_shape", reshape_shape, fc._DT_INT64),
        _tensor_proto("rope_phase", rope_phase, fc._DT_FLOAT),
        _tensor_proto("w_q", w_q, fc._DT_FLOAT),
        _tensor_proto("w_k", w_k, fc._DT_FLOAT),
        _tensor_proto("w_v", w_v, fc._DT_FLOAT),
        _tensor_proto("b_qkv", b_qkv, fc._DT_FLOAT),
        _tensor_proto("w_mlp1", w_mlp1, fc._DT_FLOAT),
        _tensor_proto("w_mlp2", w_mlp2, fc._DT_FLOAT),
        _tensor_proto("w_head", w_head, fc._DT_FLOAT),
        _tensor_proto("two", two, fc._DT_FLOAT),
        _tensor_proto("eps", eps, fc._DT_FLOAT),
        _tensor_proto("zero_f32", zero_f32, fc._DT_FLOAT),
        _tensor_proto("mask_cond", mask_cond, fc._DT_BOOL),
    ]
    raw = _build_model_bytes(
        inputs=[_vi_tensor("x", fc._DT_FLOAT, [1, 3, 16, 16])],
        outputs=[_vi_tensor("probs", fc._DT_FLOAT, [1, 4])],
        initializers=inits,
        nodes=nodes,
        value_infos=[_vi_tensor("attn_raw", fc._DT_FLOAT, [1, 16, 16])],
    )
    path.write_bytes(raw)


def _inspect_onnx(path: Path) -> tuple[dict[str, np.ndarray], dict[str, int], dict[str, int], list[dict[str, object]], list[int], list[int], int]:
    """返回 (init_arrays, init_dtypes, op_counts, node_summaries, input_dtypes, output_dtypes, vi_count)。"""
    mf = fc._parse_fields(path.read_bytes())
    gf = fc._parse_fields(next(v for f, w, v in mf if f == 7 and w == 2))
    init_dt: dict[str, int] = {}
    init_arr: dict[str, np.ndarray] = {}
    op_counts: dict[str, int] = {}
    nodes: list[dict[str, object]] = []
    in_dt: list[int] = []
    out_dt: list[int] = []
    vi_count = 0
    for fn, wt, val in gf:
        if wt != 2:
            continue
        if fn == 5:
            tf = fc._parse_fields(val)
            name = fc._get_str(tf, 8)
            dt = fc._get_int(tf, 2, 0)
            init_dt[name] = dt
            raw = next((v for f, w, v in tf if f == 9 and w == 2), b"")
            if dt == fc._DT_FLOAT16 and raw:
                init_arr[name] = np.frombuffer(raw, dtype="<f2")
            elif dt == fc._DT_FLOAT and raw:
                init_arr[name] = np.frombuffer(raw, dtype="<f4")
        elif fn == 1:
            nf = fc._parse_fields(val)
            op = fc._get_str(nf, 4)
            op_counts[op] = op_counts.get(op, 0) + 1
            attrs = {}
            for af, aw, av in nf:
                if af == 5 and aw == 2:
                    paf = fc._parse_fields(av)
                    aname = fc._get_str(paf, 1)
                    if aname == "to":
                        attrs["to"] = fc._get_int(paf, 3, 0)
                    elif aname == "value":
                        tv = next((v for f, w, v in paf if f == 5 and w == 2), None)
                        if tv is not None:
                            tf = fc._parse_fields(tv)
                            dt = fc._get_int(tf, 2, 0)
                            raw = next((v for f, w, v in tf if f == 9 and w == 2), b"")
                            attrs["value_dt"] = dt
                            if dt == fc._DT_FLOAT16 and raw:
                                attrs["value_arr"] = np.frombuffer(raw, dtype="<f2")
            nodes.append({
                "op": op,
                "name": fc._get_str(nf, 3),
                "ins": [v.decode("utf-8", "replace") for f, w, v in nf if f == 1 and w == 2],
                "outs": [v.decode("utf-8", "replace") for f, w, v in nf if f == 2 and w == 2],
                "attrs": attrs,
            })
        elif fn == 11:
            in_dt.append(fc._vi_elem_type(val)[1])
        elif fn == 12:
            out_dt.append(fc._vi_elem_type(val)[1])
        elif fn == 13:
            vi_count += 1
    return init_arr, init_dt, op_counts, nodes, in_dt, out_dt, vi_count


class _TestProfileMixin:
    def _make_profile(self) -> ModelProfile:
        return ModelProfile(
            model_id="test-tagger",
            display_name="Test Tagger",
            family="tagger_danbooru",
            tier="lite",
            min_vram_gb=1.0,
            input_size=(16, 16),
            color_order="BGR",
            tensor_layout="NCHW",
            letterbox_mode="pad_white",
            norm_mean=(0.0, 0.0, 0.0),
            norm_std=(1.0, 1.0, 1.0),
            pixel_scale=1.0,
            apply_sigmoid=False,
            files=(ModelFileSpec(filename="model.onnx", url="https://example.invalid/m.onnx", role="model"),),
        )


class TestFp16ConvertAndGuard(unittest.TestCase, _TestProfileMixin):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        with fc._LOCK:
            fc._FAILED_KEYS.clear()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_eva02_continuous_fp16_cast_count_and_accuracy(self) -> None:
        src = self.tmpdir / "model.onnx"
        _build_eva02_like_onnx(src)
        orig_bytes = src.read_bytes()

        fp16_path = fc.ensure_fp16_model(
            src,
            providers=["CPUExecutionProvider"],
            input_shape_fallback=(1, 3, 16, 16),
        )
        self.assertIsNotNone(fp16_path)
        assert fp16_path is not None
        self.assertEqual(src.read_bytes(), orig_bytes)

        init_arr, init_dt, op_counts, nodes, in_dt, out_dt, vi_count = _inspect_onnx(fp16_path)
        # 彻底消除 Cast 爆炸：全图仅输入 + 末端输出头前共 ≤4 个 Cast（此处应恰好 2 个）
        self.assertLessEqual(op_counts.get("Cast", 0), 4)
        self.assertEqual(op_counts.get("Cast", 0), 2)
        self.assertEqual(in_dt, [fc._DT_FLOAT])
        self.assertEqual(out_dt, [fc._DT_FLOAT])
        self.assertEqual(vi_count, 0)

        # 所有浮点权重与小常量均已纳入连续 FP16 机身，INT64/BOOL 不受影响
        for k in ("w_conv", "b_conv", "rope_phase", "w_q", "w_k", "w_v", "b_qkv", "w_mlp1", "w_mlp2", "w_head", "two", "eps", "zero_f32"):
            self.assertEqual(init_dt[k], fc._DT_FLOAT16, msg=f"{k} should be FP16")
        self.assertEqual(init_dt["reshape_shape"], fc._DT_INT64)
        self.assertEqual(init_dt["mask_cond"], fc._DT_BOOL)

        # eps=1e-6 安全抬底至 1e-4（不归零），掩码 -1e9 安全钳制至 -65504.0（不溢出 Inf）
        self.assertAlmostEqual(float(init_arr["eps"][0]), 1e-4, places=5)
        mask_node = next(n for n in nodes if n["name"] == "mask_const")
        self.assertEqual(mask_node["attrs"]["value_dt"], fc._DT_FLOAT16)  # type: ignore[index]
        mask_val = float(mask_node["attrs"]["value_arr"][0])  # type: ignore[index]
        self.assertTrue(np.isfinite(mask_val))
        self.assertEqual(mask_val, -65504.0)

        # 末端输出头 Sigmoid 留在 FP32（输入为 Cast(FP16->FP32) 输出，直接连 graph.output "probs"）
        head_sig = next(n for n in nodes if n["name"] == "head_sigmoid")
        self.assertEqual(head_sig["outs"], ["probs"])
        cast_to_head = next(n for n in nodes if n["op"] == "Cast" and head_sig["ins"][0] in n["outs"])  # type: ignore[operator]
        self.assertEqual(cast_to_head["attrs"]["to"], fc._DT_FLOAT)  # type: ignore[index]

        # 元数据含 v2 诊断字段且满足 3 探针严格数值门禁
        meta = json.loads((self.tmpdir / "model.fp16.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["converter_version"], "2")
        self.assertEqual(meta["cast_node_count"], 2)
        for key in ("convert_sec", "verify_sec", "max_abs_diff", "mean_abs_diff", "min_cosine_sim"):
            self.assertIn(key, meta)
        self.assertLessEqual(meta["max_abs_diff"], 0.015)
        self.assertLessEqual(meta["mean_abs_diff"], 0.002)
        self.assertGreaterEqual(meta["min_cosine_sim"], 0.999)

        # 真实 ORT 可直接加载运行
        sess = ort.InferenceSession(str(fp16_path), providers=["CPUExecutionProvider"])
        out = sess.run(None, {"x": np.full((1, 3, 16, 16), 128.0, dtype=np.float32)})[0]
        self.assertTrue(np.all(np.isfinite(out)))

        # 旧版 converter_version="1" 缓存自动失效重建为 "2"
        meta["converter_version"] = "1"
        (self.tmpdir / "model.fp16.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        with mock.patch.object(fc, "convert_onnx_file_to_fp16", wraps=fc.convert_onnx_file_to_fp16) as spy:
            rebuilt = fc.ensure_fp16_model(src, providers=["CPUExecutionProvider"])
        self.assertEqual(rebuilt, fp16_path)
        self.assertEqual(spy.call_count, 1)
        new_meta = json.loads((self.tmpdir / "model.fp16.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(new_meta["converter_version"], "2")

        # 命中有效 v2 缓存不重转
        with mock.patch.object(fc, "convert_onnx_file_to_fp16", side_effect=AssertionError("should hit cache")):
            cached = fc.ensure_fp16_model(src, providers=["CPUExecutionProvider"])
        self.assertEqual(cached, fp16_path)

    def test_multi_consumer_init_clone_cast_retarget_and_constant_float(self) -> None:
        src = self.tmpdir / "complex.onnx"
        w_shared = np.array([[0.5, -0.25], [0.25, 0.5]], dtype="<f4")
        idx_i64 = np.array([0], dtype="<i8")
        shape_i64 = np.array([1, 2], dtype="<i8")
        src.write_bytes(_build_model_bytes(
            inputs=[_vi_tensor("x", fc._DT_FLOAT, [1, 2]), _vi_tensor("idx", fc._DT_INT64, [1, 2])],
            outputs=[_vi_tensor("y_fp16", fc._DT_FLOAT, [1, 2]), _vi_tensor("y_fp32", fc._DT_FLOAT, [1, 2])],
            initializers=[
                _tensor_proto("w_shared", w_shared, fc._DT_FLOAT),
                _tensor_proto("idx_i64", idx_i64, fc._DT_INT64),
                _tensor_proto("shape_i64", shape_i64, fc._DT_INT64),
            ],
            nodes=[
                _node("Cast", ["idx"], ["idx_f"], "cast_idx", [_attr_int("to", fc._DT_FLOAT)]),
                _node("Constant", [], ["c_scalar"], "const_f", [_attr_float("value_float", 0.25)]),
                _node("ConstantOfShape", ["shape_i64"], ["cos_out"], "cos0"),
                _node("Add", ["x", "idx_f"], ["a1"], "add1"),
                _node("Add", ["a1", "c_scalar"], ["a2"], "add2"),
                _node("Add", ["a2", "cos_out"], ["a3"], "add3"),
                # w_shared 同时被 FP16 MatMul 与 FP32-only 末端 Sigmoid 分支上的 Add? 用 TopK(FP32-only) 制造混合消费
                _node("MatMul", ["a3", "w_shared"], ["y_fp16"], "mm_fp16"),
                _node("Constant", [], ["k_const"], "k_c", [_attr_tensor("value", np.array([2], dtype="<i8"), fc._DT_INT64)]),
                _node("TopK", ["w_shared", "k_const"], ["tk_v", "tk_i"], "topk0", [_attr_int("axis", -1)]),
                _node("Sigmoid", ["tk_v"], ["y_fp32"], "sig_fp32"),
            ],
        ))
        dst = self.tmpdir / "complex.fp16.onnx"
        cs = fc.convert_onnx_file_to_fp16(src, dst)
        _arr, init_dt, _ops, nodes, in_dt, out_dt, _vi = _inspect_onnx(dst)
        self.assertEqual(in_dt, [fc._DT_FLOAT, fc._DT_INT64])
        self.assertEqual(out_dt, [fc._DT_FLOAT, fc._DT_FLOAT])
        # w_shared 原件保持 FP32 给 TopK，并克隆 w_shared__fp16 给 MatMul
        self.assertEqual(init_dt["w_shared"], fc._DT_FLOAT)
        self.assertEqual(init_dt["w_shared__fp16"], fc._DT_FLOAT16)
        # 内置 Cast(to=FLOAT) 已直接改写为 to=FLOAT16
        cast_idx = next(n for n in nodes if n["name"] == "cast_idx")
        self.assertEqual(cast_idx["attrs"]["to"], fc._DT_FLOAT16)  # type: ignore[index]
        # Constant(value_float) 直接转为 FP16 TensorProto，ConstantOfShape 补齐 FP16 value
        c_node = next(n for n in nodes if n["name"] == "const_f")
        self.assertEqual(c_node["attrs"]["value_dt"], fc._DT_FLOAT16)  # type: ignore[index]
        cos_node = next(n for n in nodes if n["name"] == "cos0")
        self.assertEqual(cos_node["attrs"]["value_dt"], fc._DT_FLOAT16)  # type: ignore[index]
        self.assertLessEqual(cs["cast_node_count"], 4)
        # 真实 ORT 执行验证
        sess = ort.InferenceSession(str(dst), providers=["CPUExecutionProvider"])
        outs = sess.run(None, {"x": np.array([[1.0, 2.0]], dtype=np.float32), "idx": np.array([[1, 0]], dtype=np.int64)})
        self.assertTrue(all(np.all(np.isfinite(o)) for o in outs))

    def test_external_data_nan_reject_large_weight_and_zero_fp16_ops(self) -> None:
        ext = self.tmpdir / "ext.onnx"
        _build_eva02_like_onnx(ext, external=True)
        self.assertIsNone(fc.ensure_fp16_model(ext, providers=["CPUExecutionProvider"]))
        self.assertFalse((self.tmpdir / "ext.fp16.onnx.tmp").exists())

        # 无可转 FP16 算子（仅末端 Sigmoid）-> 返回 None
        only_fp32 = self.tmpdir / "only_fp32.onnx"
        only_fp32.write_bytes(_build_model_bytes(
            inputs=[_vi_tensor("x", fc._DT_FLOAT, [1, 4])],
            outputs=[_vi_tensor("y", fc._DT_FLOAT, [1, 4])],
            initializers=[],
            nodes=[_node("Sigmoid", ["x"], ["y"], "sig0")],
        ))
        self.assertIsNone(fc.ensure_fp16_model(only_fp32, providers=["CPUExecutionProvider"]))

        # 含 NaN 权重必须立即拒绝整张图回退 FP32
        nan_m = self.tmpdir / "nan_w.onnx"
        nan_w = np.array([[0.5, float("nan")], [0.1, 0.2]], dtype="<f4")
        nan_m.write_bytes(_build_model_bytes(
            inputs=[_vi_tensor("x", fc._DT_FLOAT, [1, 2])],
            outputs=[_vi_tensor("y", fc._DT_FLOAT, [1, 2])],
            initializers=[_tensor_proto("w_nan", nan_w, fc._DT_FLOAT)],
            nodes=[_node("MatMul", ["x", "w_nan"], ["y"], "mm0")],
        ))
        self.assertIsNone(fc.ensure_fp16_model(nan_m, providers=["CPUExecutionProvider"]))

        # 大权重矩阵 (numel > 16) 含 > 65504.0 保留 FP32，安全权重转 FP16
        unsafe = self.tmpdir / "unsafe.onnx"
        w_big = np.full((5, 5), 0.5, dtype="<f4")
        w_big[0, 0] = 70000.0
        w_safe = np.full((5, 5), 0.2, dtype="<f4")
        unsafe.write_bytes(_build_model_bytes(
            inputs=[_vi_tensor("x", fc._DT_FLOAT, [1, 5])],
            outputs=[_vi_tensor("z", fc._DT_FLOAT, [1, 5])],
            initializers=[_tensor_proto("w_big", w_big, fc._DT_FLOAT), _tensor_proto("w_safe", w_safe, fc._DT_FLOAT)],
            nodes=[_node("MatMul", ["x", "w_big"], ["y"], "mm_big"), _node("MatMul", ["y", "w_safe"], ["z"], "mm_safe")],
        ))
        dst = self.tmpdir / "unsafe.fp16.onnx"
        fc.convert_onnx_file_to_fp16(unsafe, dst)
        _arr, init_dt, _ops, _nodes, in_dt, out_dt, _vi = _inspect_onnx(dst)
        self.assertEqual(init_dt["w_big"], fc._DT_FLOAT)
        self.assertEqual(init_dt["w_safe"], fc._DT_FLOAT16)
        self.assertEqual(in_dt, [fc._DT_FLOAT])
        self.assertEqual(out_dt, [fc._DT_FLOAT])

    def test_verify_fault_injection_nan_and_diff_and_release_order(self) -> None:
        src = self.tmpdir / "model.onnx"
        _build_eva02_like_onnx(src)

        for label, bad_val in (("nan", float("nan")), ("drift", 0.5)):
            with self.subTest(case=label):
                with fc._LOCK:
                    fc._FAILED_KEYS.clear()
                events: list[str] = []

                class _FakeSess:
                    def __init__(self, is_fp16: bool) -> None:
                        self._is_fp16 = is_fp16
                        events.append("open_16" if is_fp16 else "open_32")

                    def get_inputs(self):
                        return [SimpleNamespace(name="x", type="tensor(float)", shape=[1, 3, 16, 16])]

                    def run(self, _outs, _feed):
                        arr = np.full((1, 4), 0.25, dtype=np.float32)
                        if self._is_fp16:
                            arr[0, 0] = bad_val
                        return [arr]

                    def __del__(self):
                        events.append("del_16" if self._is_fp16 else "del_32")

                res = fc.ensure_fp16_model(
                    src,
                    providers=["DmlExecutionProvider"],
                    session_factory=lambda p: _FakeSess(p.endswith(".tmp")),
                )
                self.assertIsNone(res)
                self.assertFalse((self.tmpdir / "model.fp16.onnx.tmp").exists())
                self.assertLess(events.index("del_32"), events.index("open_16"))

    def test_prepare_fp16_session_single_target_compile_and_engine_reuse(self) -> None:
        profile = self._make_profile()
        model_dir = self.tmpdir / profile.model_id
        model_dir.mkdir(parents=True, exist_ok=True)
        model_path = model_dir / "model.onnx"
        _build_eva02_like_onnx(model_path)
        labels = [
            TagLabelSpec("general", "rating"),
            TagLabelSpec("sensitive", "rating"),
            TagLabelSpec("1girl", "general"),
            TagLabelSpec("solo", "general"),
        ]
        created: list[tuple[str, str]] = []
        target_sessions: list[object] = []

        class _RealWrappedOrtSession:
            def __init__(self, path: str, *, sess_options=None, providers=None) -> None:  # noqa: ARG002
                req = providers[0] if providers else "CPUExecutionProvider"
                req_name = req[0] if isinstance(req, tuple) else str(req)
                created.append((Path(path).name, req_name))
                self._req_name = req_name
                self._inner = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
                if req_name == "DmlExecutionProvider":
                    target_sessions.append(self)

            def get_inputs(self):
                return self._inner.get_inputs()

            def get_providers(self):
                return [self._req_name, "CPUExecutionProvider"] if self._req_name != "CPUExecutionProvider" else ["CPUExecutionProvider"]

            def run(self, outs, feed):
                return self._inner.run(outs, feed)

        fake_ort = SimpleNamespace(
            GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
            ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=0),
            SessionOptions=lambda: SimpleNamespace(
                graph_optimization_level=0, enable_mem_pattern=True,
                execution_mode=0, intra_op_num_threads=1, inter_op_num_threads=1,
            ),
            InferenceSession=_RealWrappedOrtSession,
        )

        # 首次构建：1 次 CPU FP32 基准 + 仅 1 次 DmlExecutionProvider 会话（直接复用，零二次 DML 编译）
        eng = OnnxTaggerEngine(
            profile, models_root=str(self.tmpdir), labels=labels,
            provider="DmlExecutionProvider", ort_module=fake_ort, fp16_enabled=True,
        )
        self.assertEqual(eng.actual_precision, "fp16")
        self.assertTrue(eng.session_meta.get("fp16_reused_session"))
        self.assertEqual(created, [("model.onnx", "CPUExecutionProvider"), ("model.fp16.onnx.tmp", "DmlExecutionProvider")])
        self.assertEqual(len(target_sessions), 1)
        self.assertIs(eng.session, target_sessions[0])

        # 二次命中 v2 缓存：仅加载 1 次已落盘 model.fp16.onnx，零转换、零 CPU 基准
        created.clear()
        with mock.patch.object(fc, "convert_onnx_file_to_fp16", side_effect=AssertionError("should hit cache")):
            eng2 = OnnxTaggerEngine(
                profile, models_root=str(self.tmpdir), labels=labels,
                provider="DmlExecutionProvider", ort_module=fake_ort, fp16_enabled=True,
            )
        self.assertEqual(eng2.actual_precision, "fp16")
        self.assertEqual(created, [("model.fp16.onnx", "DmlExecutionProvider")])

    def test_engine_fp16_runtime_nan_fallback_to_fp32(self) -> None:
        profile = self._make_profile()
        model_dir = self.tmpdir / profile.model_id
        model_dir.mkdir(parents=True, exist_ok=True)
        model_path = model_dir / "model.onnx"
        model_path.write_bytes(b"fake-fp32-onnx")
        fp16_path = model_dir / "model.fp16.onnx"
        fp16_path.write_bytes(b"fake-fp16-onnx")
        labels = [
            TagLabelSpec("general", "rating"),
            TagLabelSpec("sensitive", "rating"),
            TagLabelSpec("1girl", "general"),
            TagLabelSpec("solo", "general"),
        ]
        calls: list[str] = []

        class _FakeOrtSession:
            def __init__(self, path: str, **_kwargs) -> None:
                self._path = path
                calls.append(Path(path).name)

            def get_inputs(self):
                return [SimpleNamespace(name="x", type="tensor(float)", shape=[1, 3, 16, 16])]

            def get_providers(self):
                return ["DmlExecutionProvider", "CPUExecutionProvider"]

            def run(self, _outs, _feed):
                if self._path.endswith(".fp16.onnx"):
                    return [np.array([[np.nan, 0.1, 0.9, 0.8]], dtype=np.float32)]
                return [np.array([[0.9, 0.1, 0.88, 0.77]], dtype=np.float32)]

        fake_ort = SimpleNamespace(
            GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
            ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=0),
            SessionOptions=lambda: SimpleNamespace(
                graph_optimization_level=0, enable_mem_pattern=True,
                execution_mode=0, intra_op_num_threads=1, inter_op_num_threads=1,
            ),
            InferenceSession=_FakeOrtSession,
        )

        # CPU Provider 下即使 fp16_enabled=True 也不启用 FP16
        cpu_eng = OnnxTaggerEngine(
            profile, models_root=str(self.tmpdir), labels=labels,
            provider="CPUExecutionProvider", ort_module=fake_ort, fp16_enabled=True,
        )
        self.assertEqual(cpu_eng.actual_precision, "fp32")
        self.assertTrue(cpu_eng.fp16_enabled)

        # 非 CPU Provider 下启用 FP16；首批评测遇到 NaN 自动重载 FP32 并重跑返回干净标签
        calls.clear()
        with mock.patch("core.tagger.engines.tagger.prepare_fp16_session", return_value=(fp16_path, None)):
            eng = OnnxTaggerEngine(
                profile, models_root=str(self.tmpdir), labels=labels,
                provider="DmlExecutionProvider", ort_module=fake_ort, fp16_enabled=True,
            )
            self.assertEqual(eng.actual_precision, "fp16")
            result = eng.predict_tensors([np.zeros((3, 16, 16), dtype=np.float32)])

        self.assertEqual(eng.actual_precision, "fp32")
        self.assertTrue(eng.session_meta.get("fp16_runtime_fallback"))
        self.assertEqual(calls, ["model.fp16.onnx", "model.onnx"])
        self.assertEqual([t.name for t in result.tags], ["1girl", "solo"])
        self.assertAlmostEqual(result.rating_probs["general"], 0.9, places=5)


if __name__ == "__main__":
    unittest.main()
