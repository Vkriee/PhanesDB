"""离线单元测试：tools/create_test_env.py 测试环境生成、隔离拷贝与故障拦截。"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

from tools.create_test_env import (
    _rmtree_force,
    create_test_env,
    find_active_data_locks,
    sanitize_test_app_settings,
    validate_paths,
)


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return (proc.stdout or "").strip()


def _init_sample_repo(repo_dir: str) -> None:
    os.makedirs(os.path.join(repo_dir, "host"), exist_ok=True)
    os.makedirs(os.path.join(repo_dir, "ui", "src"), exist_ok=True)
    os.makedirs(os.path.join(repo_dir, "plugins", "demo"), exist_ok=True)

    with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as f:
        f.write("demo repo\n")
    with open(os.path.join(repo_dir, "host", "PhanesDBHost.cs"), "w", encoding="utf-8") as f:
        f.write("// host source\n")
    with open(os.path.join(repo_dir, "ui", "src", "main.ts"), "w", encoding="utf-8") as f:
        f.write("export const x = 1;\n")
    with open(os.path.join(repo_dir, "plugins", "demo", "manifest.json"), "w", encoding="utf-8") as f:
        f.write('{"id": "demo"}\n')

    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "init main")

    _git(repo_dir, "checkout", "-b", "feature-ai")
    with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as f:
        f.write("demo repo feature-ai\n")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "feat ai")

    # 模拟源仓库已构建好的未跟踪本地产物
    dist_dir = os.path.join(repo_dir, "ui", "dist")
    os.makedirs(dist_dir, exist_ok=True)
    with open(os.path.join(dist_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write("<html>ok</html>")
    with open(os.path.join(repo_dir, "host", "ThemeDefaults.cs"), "w", encoding="utf-8") as f:
        f.write("// defaults\n")
    with open(os.path.join(repo_dir, "host", "phanesdb.ico"), "wb") as f:
        f.write(b"ICO")
    with open(os.path.join(repo_dir, "host", "PhanesDBHost.exe"), "wb") as f:
        f.write(b"HOST_EXE")
    with open(os.path.join(repo_dir, "PhanesDB.exe"), "wb") as f:
        f.write(b"LAUNCHER_EXE")


def _init_sample_prod_data(prod_dir: str) -> None:
    data_dir = os.path.join(prod_dir, "data")
    os.makedirs(os.path.join(data_dir, "config"), exist_ok=True)
    os.makedirs(os.path.join(data_dir, "ai_tagger"), exist_ok=True)
    os.makedirs(os.path.join(data_dir, "migration_backups", "001"), exist_ok=True)
    os.makedirs(os.path.join(prod_dir, "plugins", "demo", "data", "ai_index", "m1"), exist_ok=True)

    settings = {
        "preferences": {
            "auto_start": True,
            "silent_start": True,
            "theme": "dark",
        },
        "storage": {
            "db_path": os.path.join(prod_dir, "plugins", "demo", "data", "demo.db"),
            "thumbs_db_path": os.path.join(prod_dir, "data", "thumbs_cache.db"),
        },
        "plugins_global": {
            "paths": {
                "library_root": r"E:\MediaLibrary",
            }
        },
    }
    with open(os.path.join(data_dir, "app_settings.json"), "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
    with open(os.path.join(data_dir, "migration_state.json"), "w", encoding="utf-8") as f:
        json.dump({"last_applied": 29, "history": []}, f)
    with open(os.path.join(data_dir, "thumbs_cache.db"), "wb") as f:
        f.write(b"SQLITE_THUMBS")
    with open(os.path.join(data_dir, "config", "theme.json"), "w", encoding="utf-8") as f:
        f.write('{"preset":"fluent-dark"}')
    with open(os.path.join(data_dir, "ai_tagger", "custom.json"), "w", encoding="utf-8") as f:
        f.write("[]")

    # 不应拷贝的运行期/备份/临时文件
    with open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8") as f:
        json.dump({"pid": 99999999, "base_url": "http://127.0.0.1:1"}, f)
    with open(os.path.join(data_dir, ".bootstrap_state.json"), "w", encoding="utf-8") as f:
        f.write("{}")
    with open(os.path.join(data_dir, "migration_backups", "001", "old.db"), "wb") as f:
        f.write(b"BACKUP")
    with open(os.path.join(data_dir, "config", "temp.tmp"), "w", encoding="utf-8") as f:
        f.write("tmp")

    with open(os.path.join(prod_dir, "plugins", "demo", "config.json"), "w", encoding="utf-8") as f:
        f.write('{"enabled": true}')
    with open(os.path.join(prod_dir, "plugins", "demo", "data", "demo.db"), "wb") as f:
        f.write(b"SQLITE_DEMO")
    with open(
        os.path.join(prod_dir, "plugins", "demo", "data", "ai_index", "m1", "vec.bin"), "wb"
    ) as f:
        f.write(b"VEC")


class TestCreateTestEnv(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.repo_dir = os.path.join(self.root, "repo")
        self.prod_dir = os.path.join(self.root, "prod")
        self.target_parent = os.path.join(self.root, "out")
        os.makedirs(self.repo_dir, exist_ok=True)
        os.makedirs(self.prod_dir, exist_ok=True)
        os.makedirs(self.target_parent, exist_ok=True)
        _init_sample_repo(self.repo_dir)
        _init_sample_prod_data(self.prod_dir)

    def tearDown(self) -> None:
        if os.path.isdir(self.root):
            _rmtree_force(self.root)
        self._tmp.cleanup()

    def test_validate_paths_rejects_overlap_and_bad_name(self) -> None:
        with self.assertRaises(ValueError):
            validate_paths(self.repo_dir, self.prod_dir, self.repo_dir, "sub")
        with self.assertRaises(ValueError):
            validate_paths(self.repo_dir, self.prod_dir, self.prod_dir, "sub")
        with self.assertRaises(ValueError):
            validate_paths(self.repo_dir, self.prod_dir, self.root, "prod")
        with self.assertRaises(ValueError):
            validate_paths(self.repo_dir, self.prod_dir, self.target_parent, "../escape")

    def test_fault_injection_blocks_running_pid_and_wal_files(self) -> None:
        # 注入存活 PID（当前测试进程 PID）
        runtime_path = os.path.join(self.prod_dir, "data", "runtime.json")
        with open(runtime_path, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid()}, f)

        issues = find_active_data_locks(self.prod_dir)
        self.assertTrue(any("PID=" in item for item in issues))

        with self.assertRaises(RuntimeError):
            create_test_env(
                source_repo=self.repo_dir,
                target_parent=self.target_parent,
                data_from=self.prod_dir,
                skip_bootstrap=True,
                log_cb=lambda _m: None,
            )

        # 移除存活 PID，改为注入 SQLite WAL 残留
        os.remove(runtime_path)
        wal_path = os.path.join(self.prod_dir, "plugins", "demo", "data", "demo.db-wal")
        with open(wal_path, "wb") as f:
            f.write(b"WAL")

        issues_wal = find_active_data_locks(self.prod_dir)
        self.assertTrue(any("demo.db-wal" in item for item in issues_wal))

        with self.assertRaises(RuntimeError):
            create_test_env(
                source_repo=self.repo_dir,
                target_parent=self.target_parent,
                data_from=self.prod_dir,
                skip_bootstrap=True,
                log_cb=lambda _m: None,
            )

    def test_end_to_end_clone_reuse_build_and_sanitize_data(self) -> None:
        res = create_test_env(
            source_repo=self.repo_dir,
            target_parent=self.target_parent,
            data_from=self.prod_dir,
            skip_bootstrap=True,
            log_cb=lambda _m: None,
        )
        test_dir = res["test_dir"]
        self.assertEqual(res["branch"], "feature-ai")
        self.assertEqual(os.path.basename(test_dir), "PhanesDB-Test-feature-ai")

        # 构建产物复用且时间戳不旧于源码依赖
        self.assertIn("ui/dist", res["reused_artifacts"])
        self.assertIn("host/PhanesDBHost.exe", res["reused_artifacts"])
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "ui", "dist", "index.html")))
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "PhanesDB.exe")))
        host_exe = os.path.join(test_dir, "host", "PhanesDBHost.exe")
        host_cs = os.path.join(test_dir, "host", "PhanesDBHost.cs")
        self.assertGreaterEqual(os.path.getmtime(host_exe), os.path.getmtime(host_cs))

        # 数据选择性拷贝 & 跳过运行期和备份目录
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "data", "thumbs_cache.db")))
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "data", "config", "theme.json")))
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "data", "ai_tagger", "custom.json")))
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "plugins", "demo", "config.json")))
        self.assertTrue(os.path.isfile(os.path.join(test_dir, "plugins", "demo", "data", "demo.db")))
        self.assertTrue(
            os.path.isfile(
                os.path.join(test_dir, "plugins", "demo", "data", "ai_index", "m1", "vec.bin")
            )
        )
        self.assertFalse(os.path.exists(os.path.join(test_dir, "data", "runtime.json")))
        self.assertFalse(os.path.exists(os.path.join(test_dir, "data", ".bootstrap_state.json")))
        self.assertFalse(os.path.exists(os.path.join(test_dir, "data", "migration_backups")))
        self.assertFalse(os.path.exists(os.path.join(test_dir, "data", "config", "temp.tmp")))

        # app_settings.json 脱敏：关闭自启 & storage 绝对路径改写为相对路径
        with open(os.path.join(test_dir, "data", "app_settings.json"), "r", encoding="utf-8") as f:
            sanitized = json.load(f)
        self.assertFalse(sanitized["preferences"]["auto_start"])
        self.assertFalse(sanitized["preferences"]["silent_start"])
        self.assertEqual(sanitized["storage"]["db_path"], "plugins/demo/data/demo.db")
        self.assertEqual(sanitized["storage"]["thumbs_db_path"], "data/thumbs_cache.db")
        self.assertEqual(res["copy_info"]["library_root"], r"E:\MediaLibrary")

        # 目标目录已存在时默认拦截，传 overwrite=True 时可清理只读 .git 并重建
        with self.assertRaises(FileExistsError):
            create_test_env(
                source_repo=self.repo_dir,
                target_parent=self.target_parent,
                data_from=self.prod_dir,
                skip_bootstrap=True,
                log_cb=lambda _m: None,
            )

        res2 = create_test_env(
            source_repo=self.repo_dir,
            target_parent=self.target_parent,
            data_from=self.prod_dir,
            skip_bootstrap=True,
            overwrite=True,
            log_cb=lambda _m: None,
        )
        self.assertEqual(res2["test_dir"], test_dir)

    def test_different_branch_skips_reusing_current_branch_build(self) -> None:
        res = create_test_env(
            source_repo=self.repo_dir,
            target_parent=self.target_parent,
            data_from=self.prod_dir,
            branch="main",
            name="main-test",
            skip_bootstrap=True,
            log_cb=lambda _m: None,
        )
        self.assertEqual(res["branch"], "main")
        self.assertEqual(res["reused_artifacts"], [])
        self.assertFalse(os.path.exists(os.path.join(res["test_dir"], "ui", "dist")))

    def test_sanitize_keeps_unrelated_external_storage_path_intact(self) -> None:
        custom_settings = os.path.join(self.root, "custom_settings.json")
        with open(custom_settings, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "preferences": {"auto_start": True},
                    "storage": {"db_path": r"Z:\External\custom.db"},
                },
                f,
            )
        info = sanitize_test_app_settings(
            custom_settings, data_from=self.prod_dir, log_cb=lambda _m: None
        )
        self.assertTrue(info["updated"])
        with open(custom_settings, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        self.assertFalse(loaded["preferences"]["auto_start"])
        self.assertEqual(loaded["storage"]["db_path"], r"Z:\External\custom.db")

    def test_migration_runner_cli_direct_invocation_imports_tools_package(self) -> None:
        """回归测试：直接脚本路径执行 tools/migrations/runner.py 时可正确导入 tools.migrations.runner。"""
        import sqlite3
        import sys

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        runner_script = os.path.join(repo_root, "tools", "migrations", "runner.py")
        fake_root = os.path.join(self.root, "mig_cli_test")
        pdata = os.path.join(fake_root, "plugins", "demo", "data")
        os.makedirs(os.path.join(fake_root, "data"), exist_ok=True)
        os.makedirs(pdata, exist_ok=True)
        os.makedirs(os.path.join(fake_root, "tools", "migrations"), exist_ok=True)

        # 复制真实迁移脚本 030 到临时根目录并准备一个 v10 最小库触发迁移
        src_030 = os.path.join(repo_root, "tools", "migrations", "030_local_ai_tagging.py")
        with open(src_030, "r", encoding="utf-8") as f_in:
            with open(
                os.path.join(fake_root, "tools", "migrations", "030_local_ai_tagging.py"),
                "w",
                encoding="utf-8",
            ) as f_out:
                f_out.write(f_in.read())
        with open(os.path.join(fake_root, "data", "migration_state.json"), "w", encoding="utf-8") as f:
            json.dump({"last_applied": 29, "history": []}, f)

        db_path = os.path.join(pdata, "demo.db")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE works (id INTEGER PRIMARY KEY)")
            conn.execute("PRAGMA user_version = 10")
            conn.commit()
        finally:
            conn.close()

        proc = subprocess.run(
            [sys.executable, runner_script, fake_root],
            cwd=fake_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        with open(os.path.join(fake_root, "data", "migration_state.json"), "r", encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["last_applied"], 30)


if __name__ == "__main__":
    unittest.main()
