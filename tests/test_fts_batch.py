"""批量 FTS5 同步引擎测试：逐列等价、O(1) 查询数护栏与事务回滚故障注入。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from core.db import fts_batch
from core.db.ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds
from core.db.database import MediaDatabase
from core.db.fts_batch import (
    _build_ai_threshold_sql,
    resolve_fts_ai_thresholds,
    sync_works_fts_bulk,
    sync_works_fts_in_conn,
)


class _FakeTagDict:
    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self._mapping = mapping
        self.calls: list[str] = []

    def get_all_terms(self, tag_name: str) -> list[str]:
        self.calls.append(tag_name)
        return list(self._mapping.get(tag_name, []))


def _make_db(tmpdir: str, name: str) -> MediaDatabase:
    return MediaDatabase(os.path.join(tmpdir, f"{name}.db"))


def _seed_rich_dataset(db: MediaDatabase) -> dict[str, int]:
    """写入覆盖手工标签、作者命名空间、tags_json、AI 阈值、译名斜杠、中文短词、多页 alt_text 的样本数据。"""
    conn = db._get_conn()
    c1 = int(
        conn.execute(
            "INSERT INTO creators (source, handle, display_name) VALUES ('pixiv', 'h_alice', '爱丽丝')"
        ).lastrowid
    )
    c2 = int(
        conn.execute(
            "INSERT INTO creators (source, handle, display_name) VALUES ('pixiv', 'h_bob', 'Bob 画师')"
        ).lastrowid
    )
    c3 = int(
        conn.execute(
            "INSERT INTO creators (source, handle, display_name) VALUES ('pixiv', '', '')"
        ).lastrowid
    )

    tags_json_1 = json.dumps(
        [
            {"name": "blue_sky", "translated_name": "蓝天 / 青空", "namespace": "general"},
            {"name": "skip_json_artist", "translated_name": "跳过作者", "namespace": "artist"},
            {"name": "skip_json_cos", "translated_name": "跳过Coser", "namespace": "Cosplayer"},
            "not-a-dict",
        ],
        ensure_ascii=False,
    )
    w1 = int(
        conn.execute(
            """
            INSERT INTO works (
                source, work_id, creator_id, title, content_text, tags_json,
                author_handle, author_name, media_count, cover_rel_path, extra_metadata_json, trashed_at
            ) VALUES ('pixiv', '1001', ?, '猫娘', '夜空星光', ?, 'auth_a', '作者A', 3, 'pixiv/1001/0.jpg', '{}', 0)
            """,
            (c1, tags_json_1),
        ).lastrowid
    )
    # 损坏 JSON + 多语言重复标签 + 空 author/creator 后缀测试
    w2 = int(
        conn.execute(
            """
            INSERT INTO works (
                source, work_id, creator_id, title, content_text, tags_json,
                author_handle, author_name, media_count, cover_rel_path, extra_metadata_json, trashed_at
            ) VALUES ('pixiv', '1002', ?, 'Short', 'AB', '{broken json', '', '', 1, 'pixiv/1002/0.jpg', '{}', 0)
            """,
            (c2,),
        ).lastrowid
    )
    # 全空文本与无标签作品（用于覆盖 short_grams 为空时不写入 works_fts_short）
    w3 = int(
        conn.execute(
            """
            INSERT INTO works (
                source, work_id, creator_id, title, content_text, tags_json,
                author_handle, author_name, media_count, cover_rel_path, extra_metadata_json, trashed_at
            ) VALUES ('pixiv', '', ?, '', '', '[]', '', '', 0, '', '{}', 0)
            """,
            (c3,),
        ).lastrowid
    )

    tag_defs = [
        ("miku", "初音 / 初音未来 / miku", "general"),
        ("shared_tag", "共用词 / 重复词", "hashtag"),
        ("artist_tag", "画师标签", "artist"),
        ("group_tag", "社团标签", "group"),
        ("cos_tag", "角色扮演者", "cosplayer"),
    ]
    tag_ids: dict[str, int] = {}
    for name, tr, ns in tag_defs:
        tag_ids[name] = int(
            conn.execute(
                "INSERT INTO tags (name, translated_name, namespace) VALUES (?, ?, ?)",
                (name, tr, ns),
            ).lastrowid
        )
    for name in ("miku", "shared_tag", "artist_tag", "group_tag", "cos_tag"):
        conn.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (?, ?)", (w1, tag_ids[name]))
    conn.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (?, ?)", (w2, tag_ids["shared_tag"]))

    # AI 标签：覆盖 general/character 边界、大小写 namespace、author 过滤
    ai_rows = [
        (w1, "long_hair", "长发 / 长髮", "general", "wd14", 0.90),
        (w1, "low_gen", "低于阈值", "general", "wd14", 0.44),
        (w1, "edge_gen", "刚好命中", "general", "wd14", 0.45),
        (w1, "char_pass", "达标角色", "CHARACTER", "wd14", 0.85),
        (w1, "char_fail", "未达标角色", "character", "wd14", 0.84),
        (w1, "ai_artist_skip", "AI作者跳过", "artist", "wd14", 0.99),
        (w2, "long_hair", "长发", "general", "wd14", 0.80),
        (w2, "char_pass", "达标角色", "character", "wd14", 0.91),
    ]
    conn.executemany(
        """
        INSERT INTO ai_work_tags (work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 1, 100)
        """,
        ai_rows,
    )

    # 刻意乱序插入 media_index，且包含空 alt_text，验证 ORDER BY media_index 拼接顺序
    media_rows = [
        (w1, 2, "pixiv/1001/2.jpg", "第三页"),
        (w1, 0, "pixiv/1001/0.jpg", "第一页"),
        (w1, 1, "pixiv/1001/1.jpg", ""),
        (w1, 3, "pixiv/1001/3.jpg", "第四页"),
        (w2, 0, "pixiv/1002/0.jpg", "单页说明"),
    ]
    conn.executemany(
        "INSERT INTO media_files (work_id, media_index, rel_path, media_type, alt_text) VALUES (?, ?, ?, 'image', ?)",
        media_rows,
    )
    conn.commit()
    return {"w1": w1, "w2": w2, "w3": w3, "missing": 999999}


def _dump_fts(conn: sqlite3.Connection, rowids: list[int]) -> tuple[dict[int, tuple], dict[int, str]]:
    placeholders = ",".join("?" for _ in rowids)
    fts_rows = conn.execute(
        f"""
        SELECT rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text
        FROM works_fts
        WHERE rowid IN ({placeholders})
        ORDER BY rowid
        """,
        rowids,
    ).fetchall()
    short_rows = conn.execute(
        f"SELECT rowid, grams FROM works_fts_short WHERE rowid IN ({placeholders}) ORDER BY rowid",
        rowids,
    ).fetchall()
    return {int(r[0]): tuple(r[1:]) for r in fts_rows}, {int(r[0]): r[1] for r in short_rows}


class FtsBatchTests(unittest.TestCase):
    def test_threshold_helpers_match_ai_tag_ops(self) -> None:
        self.assertEqual(resolve_fts_ai_thresholds(None), resolve_ai_tag_thresholds(None))
        custom = {"General": 0.52, "character": 0.77, "Copyright": 0.61}
        self.assertEqual(resolve_fts_ai_thresholds(custom), resolve_ai_tag_thresholds(None, custom))
        self.assertEqual(_build_ai_threshold_sql(custom), build_ai_threshold_sql(custom))

        class _FakeDb:
            _ai_tag_thresholds = {"general": 0.3, "character": 0.6}

        self.assertEqual(resolve_fts_ai_thresholds(_FakeDb()), resolve_ai_tag_thresholds(_FakeDb()))

    def test_column_by_column_equivalence_in_conn_and_bulk(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ref_db = _make_db(tmpdir, "ref")
            batch_db = _make_db(tmpdir, "batch")
            bulk_db = _make_db(tmpdir, "bulk")
            try:
                ids_ref = _seed_rich_dataset(ref_db)
                ids_batch = _seed_rich_dataset(batch_db)
                ids_bulk = _seed_rich_dataset(bulk_db)
                self.assertEqual(ids_ref, ids_batch)
                self.assertEqual(ids_ref, ids_bulk)
                target_ids = [ids_ref["w1"], ids_ref["w2"], ids_ref["w3"], ids_ref["missing"]]

                # 在 missing 上预设陈旧 FTS 行，确认全部路径都会删除残留且不重新插入
                for db in (ref_db, batch_db, bulk_db):
                    c = db._get_conn()
                    c.execute(
                        "INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text) "
                        "VALUES (?, 'stale', 'stale', 'stale', 'stale', 'stale', 'stale', 'stale')",
                        (ids_ref["missing"],),
                    )
                    c.execute("INSERT INTO works_fts_short(rowid, grams) VALUES (?, 'st ta al')", (ids_ref["missing"],))
                    c.commit()

                fake_dict = _FakeTagDict(
                    {
                        "miku": ["初音ミク", "Hatsune Miku", "MIKU"],
                        "shared_tag": ["共享词", "shared term"],
                        "long_hair": ["ロングヘア", "long hair"],
                    }
                )
                fake_dict_batch = _FakeTagDict(fake_dict._mapping)
                fake_dict_bulk = _FakeTagDict(fake_dict._mapping)

                # 1) 参考实现：逐条调用 db._sync_work_fts
                ref_conn = ref_db._get_conn()
                with mock.patch("core.db.schema.default_tag_dict", return_value=fake_dict):
                    for wid in target_ids:
                        ref_db._sync_work_fts(ref_conn, wid)
                ref_conn.commit()
                ref_fts, ref_short = _dump_fts(ref_conn, target_ids)

                # 2) sync_works_fts_in_conn（含重复、无效、布尔值过滤，并验证词典缓存去重）
                batch_conn = batch_db._get_conn()
                noisy_ids = [ids_batch["w1"], ids_batch["w1"], 0, -5, "bad", True, ids_batch["w2"], ids_batch["w3"], ids_batch["missing"]]
                with mock.patch.object(fts_batch, "default_tag_dict", return_value=fake_dict_batch):
                    synced_count = sync_works_fts_in_conn(batch_conn, noisy_ids)
                batch_conn.commit()
                self.assertEqual(synced_count, 4)
                # shared_tag 与 long_hair 在 w1 和 w2 中各出现一次，但词典缓存确保各自只查询 1 次
                self.assertEqual(fake_dict_batch.calls.count("shared_tag"), 1)
                self.assertEqual(fake_dict_batch.calls.count("long_hair"), 1)
                batch_fts, batch_short = _dump_fts(batch_conn, target_ids)

                self.assertEqual(batch_fts, ref_fts)
                self.assertEqual(batch_short, ref_short)
                self.assertNotIn(ids_ref["missing"], batch_fts)
                self.assertNotIn(ids_ref["missing"], batch_short)
                self.assertNotIn(ids_ref["w3"], batch_short)
                self.assertEqual(batch_fts[ids_ref["w1"]][6], "第一页 第三页 第四页")
                self.assertIn("skip_json_artist", batch_fts[ids_ref["w1"]][3])
                self.assertIn("skip_json_cos", batch_fts[ids_ref["w1"]][3])
                self.assertIn("artist_tag", batch_fts[ids_ref["w1"]][3])
                self.assertIn("group_tag", batch_fts[ids_ref["w1"]][3])
                self.assertIn("cos_tag", batch_fts[ids_ref["w1"]][3])
                self.assertIn("ai_artist_skip", batch_fts[ids_ref["w1"]][3])
                self.assertNotIn("low_gen", batch_fts[ids_ref["w1"]][3])
                self.assertNotIn("char_fail", batch_fts[ids_ref["w1"]][3])
                self.assertIn("edge_gen", batch_fts[ids_ref["w1"]][3])
                self.assertIn("char_pass", batch_fts[ids_ref["w1"]][3])
                self.assertIn("初音未来", batch_fts[ids_ref["w1"]][3])
                self.assertIn("猫娘", batch_short[ids_ref["w1"]])
                self.assertIn("作者", batch_short[ids_ref["w1"]])
                self.assertIn("爱丽", batch_short[ids_ref["w1"]])

                # 3) sync_works_fts_bulk（按小 chunk_size=2 分两批验证）
                with mock.patch.object(fts_batch, "default_tag_dict", return_value=fake_dict_bulk):
                    bulk_synced = sync_works_fts_bulk(bulk_db, noisy_ids, chunk_size=2)
                self.assertEqual(bulk_synced, 4)
                bulk_fts, bulk_short = _dump_fts(bulk_db._get_conn(), target_ids)
                self.assertEqual(bulk_fts, ref_fts)
                self.assertEqual(bulk_short, ref_short)

                # 4) 验证自定义 ai_thresholds 与 skip_ai_tags=True 语义
                custom_th = {"general": 0.85, "character": 0.90}
                with mock.patch("core.db.schema.default_tag_dict", return_value=fake_dict):
                    ref_db._sync_work_fts(ref_conn, ids_ref["w1"], ai_thresholds=custom_th)
                ref_conn.commit()
                with mock.patch.object(fts_batch, "default_tag_dict", return_value=fake_dict_batch):
                    sync_works_fts_in_conn(batch_conn, [ids_batch["w1"]], ai_thresholds=custom_th)
                batch_conn.commit()
                self.assertEqual(
                    _dump_fts(batch_conn, [ids_batch["w1"]]),
                    _dump_fts(ref_conn, [ids_ref["w1"]]),
                )

                with mock.patch.object(fts_batch, "default_tag_dict", return_value=fake_dict_batch):
                    sync_works_fts_in_conn(batch_conn, [ids_batch["w1"]], skip_ai_tags=True)
                batch_conn.commit()
                skip_fts, _ = _dump_fts(batch_conn, [ids_batch["w1"]])
                self.assertNotIn("long_hair", skip_fts[ids_batch["w1"]][3])
                self.assertIn("miku", skip_fts[ids_batch["w1"]][3])

                # 5) 验证默认 row_factory=None（纯元组连接）亦可正常工作
                raw_conn = sqlite3.connect(batch_db.db_path)
                try:
                    raw_conn.row_factory = None
                    with mock.patch.object(fts_batch, "default_tag_dict", return_value=fake_dict_batch):
                        sync_works_fts_in_conn(raw_conn, [ids_batch["w2"]])
                    raw_conn.commit()
                    self.assertEqual(
                        _dump_fts(raw_conn, [ids_batch["w2"]]),
                        _dump_fts(ref_conn, [ids_ref["w2"]]),
                    )
                finally:
                    raw_conn.close()

                # 6) 空入参直接返回 0
                self.assertEqual(sync_works_fts_in_conn(batch_conn, []), 0)
                self.assertEqual(sync_works_fts_bulk(bulk_db, [0, -1, "x"]), 0)
            finally:
                ref_db.close_all()
                batch_db.close_all()
                bulk_db.close_all()

    def test_o1_select_statement_guardrail_for_50_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = _make_db(tmpdir, "trace")
            try:
                conn = db._get_conn()
                cid = int(
                    conn.execute("INSERT INTO creators (source, handle, display_name) VALUES ('pixiv', 'h_perf', 'Perf')").lastrowid
                )
                tid = int(conn.execute("INSERT INTO tags (name, translated_name, namespace) VALUES ('cat', '猫', 'general')").lastrowid)
                wids: list[int] = []
                for idx in range(50):
                    wid = int(
                        conn.execute(
                            "INSERT INTO works (source, work_id, creator_id, title, content_text, tags_json, author_handle, author_name, media_count, cover_rel_path, extra_metadata_json, trashed_at) "
                            "VALUES ('pixiv', ?, ?, ?, '正文', '[]', 'a', 'A', 1, 'p.jpg', '{}', 0)",
                            (f"p_{idx}", cid, f"标题{idx}"),
                        ).lastrowid
                    )
                    conn.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (?, ?)", (wid, tid))
                    conn.execute(
                        "INSERT INTO ai_work_tags (work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at) "
                        "VALUES (?, 'sky', '天空', 'general', 'wd14', 0.9, 1, 10)",
                        (wid,),
                    )
                    conn.execute(
                        "INSERT INTO media_files (work_id, media_index, rel_path, media_type, alt_text) VALUES (?, 0, ?, 'image', ?)",
                        (wid, f"p/{idx}.jpg", f"说明{idx}"),
                    )
                    wids.append(wid)
                conn.commit()

                traced_selects: list[str] = []

                def _trace(sql: str) -> None:
                    if sql.lstrip().upper().startswith("SELECT"):
                        traced_selects.append(sql)

                conn.set_trace_callback(_trace)
                try:
                    synced = sync_works_fts_in_conn(conn, wids)
                    conn.commit()
                finally:
                    conn.set_trace_callback(None)

                self.assertEqual(synced, 50)
                self.assertLessEqual(len(traced_selects), 6, msg=f"unexpected SELECT count={len(traced_selects)}: {traced_selects}")
                self.assertEqual(len(traced_selects), 4)

                traced_skip: list[str] = []
                conn.set_trace_callback(lambda sql: traced_skip.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
                try:
                    sync_works_fts_in_conn(conn, wids, skip_ai_tags=True)
                    conn.commit()
                finally:
                    conn.set_trace_callback(None)
                self.assertEqual(len(traced_skip), 3)
            finally:
                db.close_all()

    def test_fault_injection_rolls_back_entire_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = _make_db(tmpdir, "rollback")
            try:
                ids = _seed_rich_dataset(db)
                target_ids = [ids["w1"], ids["w2"]]
                conn = db._get_conn()

                # 写入哨兵 FTS 记录；若故障注入未能完整回滚，哨兵会被 DELETE 清空或覆盖
                for wid in target_ids:
                    conn.execute(
                        "INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text) "
                        "VALUES (?, ?, ?, 'orig_content', 'orig_tags', 'orig_author', 'orig_creator', 'orig_alt')",
                        (wid, f"orig_{wid}", f"sentinel_{wid}"),
                    )
                    conn.execute("INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)", (wid, f"sg_{wid}"))
                conn.commit()
                before_fts, before_short = _dump_fts(conn, target_ids)

                class _ExplodingDict:
                    def __init__(self) -> None:
                        self._calls = 0

                    def get_all_terms(self, tag_name: str) -> list[str]:
                        self._calls += 1
                        if self._calls >= 2:
                            raise RuntimeError("injected fts sync failure")
                        return []

                # DELETE FROM works_fts* 已执行后抛异常，验证 BEGIN IMMEDIATE + ROLLBACK 完整恢复原数据
                with mock.patch.object(fts_batch, "default_tag_dict", return_value=_ExplodingDict()):
                    with self.assertRaisesRegex(RuntimeError, "injected fts sync failure"):
                        sync_works_fts_bulk(db, target_ids, chunk_size=10)

                after_fts, after_short = _dump_fts(conn, target_ids)
                self.assertEqual(after_fts, before_fts)
                self.assertEqual(after_short, before_short)
            finally:
                db.close_all()


if __name__ == "__main__":
    unittest.main()
