"""
离线单元测试与故障注入：
1. core/creeper/_resume.py 无 aiofiles 依赖、流式断点续传、异常与取消场景下缓冲区落盘及 Windows 句柄释放
2. tools/bootstrap.py 与 tools/create_test_env.py 的 `# no-deps` 解析、镜像回退、退役包清理容错与委托
3. plugins/ehentai/parser.py 基于标准库 html.parser 的三级解析、畸形 HTML 容错与脚本标签防误判
"""

from __future__ import annotations

import asyncio
import inspect
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx

from core.creeper import _resume
from plugins.ehentai import parser as eh_parser
from tools import bootstrap, create_test_env

class _FakeStreamResponse:
  def __init__(self, chunks: list[bytes], *, status_code: int = 200, headers: dict[str, str] | None = None,
    fail_after: int | None = None, fail_exc: BaseException | None = None) -> None:
    self._chunks = list(chunks)
    self.status_code = status_code
    self.headers = httpx.Headers(headers or {})
    self._fail_after = fail_after
    self._fail_exc = fail_exc

  async def aiter_bytes(self):
    for idx, chunk in enumerate(self._chunks):
      if self._fail_after is not None and idx == self._fail_after:
        assert self._fail_exc is not None
        raise self._fail_exc
      yield chunk
      await asyncio.sleep(0)

class TestResumeWithoutAiofiles(unittest.TestCase):
  def test_no_aiofiles_dependency_in_resume_module(self) -> None:
    src = inspect.getsource(_resume)
    self.assertNotIn("aiofiles", src)
    self.assertNotIn("aiofiles", _resume.__dict__)

  def test_write_200_multichunk_atomic_replace(self) -> None:
    async def _run() -> None:
      with tempfile.TemporaryDirectory() as td:
        tmp_path = os.path.join(td, "file.bin.part")
        save_path = os.path.join(td, "file.bin")
        req = httpx.Request("GET", "https://example.com/file.bin")
        state = _resume.ResumeDownloadState(req, tmp_path, save_path, chunk_size=5)
        payload = b"hello-world-stream-123"
        resp = _FakeStreamResponse([b"he", b"", b"llo", b"-wor", b"ld-stream-123"], status_code=200,
          headers={"content-length": str(len(payload)), "etag": '"abc"'})
        written = await state.write_200_response(resp)  # type: ignore[arg-type]
        self.assertEqual(written, len(payload))
        self.assertFalse(os.path.exists(tmp_path))
        with open(save_path, "rb") as f:
          self.assertEqual(f.read(), payload)

    asyncio.run(_run())

  def test_fault_injection_runtime_error_flushes_and_resumes_206(self) -> None:
    async def _run() -> None:
      with tempfile.TemporaryDirectory() as td:
        tmp_path = os.path.join(td, "file.bin.part")
        save_path = os.path.join(td, "file.bin")
        req = httpx.Request("GET", "https://example.com/file.bin")
        state = _resume.ResumeDownloadState(req, tmp_path, save_path, chunk_size=1024)
        full_data = b"0123456789ABCDEF"
        part_resp = _FakeStreamResponse([b"0123", b"4567", b"89AB"], status_code=200,
          headers={"content-length": str(len(full_data)), "etag": '"v1"'}, fail_after=2,
          fail_exc=RuntimeError("network reset"))
        with self.assertRaises(RuntimeError):
          await state.write_200_response(part_resp)  # type: ignore[arg-type]

        # 句柄必须已释放且缓冲已落盘，立即可读取/检查
        self.assertTrue(os.path.isfile(tmp_path))
        with open(tmp_path, "rb") as f:
          self.assertEqual(f.read(), b"01234567")

        state.sync_disk_progress()
        self.assertEqual(state.resumed_bytes, 8)
        resume_req, is_resuming = state.prepare_request()
        self.assertTrue(is_resuming)
        self.assertEqual(resume_req.headers["Range"], "bytes=8-")

        resp_206 = _FakeStreamResponse([b"89AB", b"CDEF"], status_code=206,
          headers={"content-range": f"bytes 8-15/{len(full_data)}", "etag": '"v1"'})
        total = await state.write_206_response(resp_206)  # type: ignore[arg-type]
        self.assertEqual(total, len(full_data))
        self.assertEqual(resp_206.status_code, 200)
        self.assertFalse(os.path.exists(tmp_path))
        with open(save_path, "rb") as f:
          self.assertEqual(f.read(), full_data)

    asyncio.run(_run())

  def test_fault_injection_cancel_flushes_and_releases_windows_handle(self) -> None:
    async def _run() -> None:
      with tempfile.TemporaryDirectory() as td:
        tmp_path = os.path.join(td, "cancel.bin.part")
        save_path = os.path.join(td, "cancel.bin")
        req = httpx.Request("GET", "https://example.com/cancel.bin")
        state = _resume.ResumeDownloadState(req, tmp_path, save_path, chunk_size=1024)
        cancel_resp = _FakeStreamResponse([b"part1-", b"part2-", b"part3"], status_code=200,
          headers={"content-length": "17"}, fail_after=2, fail_exc=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
          await state.write_200_response(cancel_resp)  # type: ignore[arg-type]

        with open(tmp_path, "rb") as f:
          self.assertEqual(f.read(), b"part1-part2-")
        # Windows 下若句柄未关闭，remove 会抛 PermissionError
        os.remove(tmp_path)
        self.assertFalse(os.path.exists(tmp_path))

    asyncio.run(_run())

class TestBootstrapNoDepsAndPrune(unittest.TestCase):
  def test_required_modules_and_real_requirements_txt(self) -> None:
    self.assertNotIn("aiofiles", bootstrap.REQUIRED_MODULES)
    self.assertNotIn("lxml", bootstrap.REQUIRED_MODULES)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    req_path = os.path.join(repo_root, "requirements.txt")
    normal, no_deps = bootstrap.parse_requirements_file(req_path)

    normal_names = {s.split("[", 1)[0].split(">=", 1)[0].strip().lower() for s in normal}
    self.assertNotIn("aiofiles", normal_names)
    self.assertNotIn("lxml", normal_names)
    self.assertNotIn("numpy", normal_names)
    self.assertNotIn("onnxruntime-directml", normal_names)
    self.assertEqual(len(normal), 6)
    self.assertIn("curl-cffi", normal_names)
    self.assertIn("pycryptodome", normal_names)
    self.assertIn("jmcomic", normal_names)
    self.assertEqual(len(no_deps), 0)
    for pkg in ("sympy", "mpmath", "protobuf", "packaging", "flatbuffers"):
      self.assertNotIn(pkg, bootstrap.RETIRED_PACKAGES)
    self.assertIn("aiofiles", bootstrap.RETIRED_PACKAGES)
    self.assertIn("lxml", bootstrap.RETIRED_PACKAGES)

  def test_ai_tagging_hardware_backend_config_normalization(self) -> None:
    from core.app_config import _FALLBACK_APP_SETTINGS, _normalize_ai_tagging

    self.assertEqual(_FALLBACK_APP_SETTINGS["ai_tagging"]["hardware_backend"], "auto")
    self.assertEqual(_normalize_ai_tagging({})["hardware_backend"], "auto")
    for valid in ("auto", "cpu", "nvidia", "amd"):
      self.assertEqual(_normalize_ai_tagging({"hardware_backend": valid})["hardware_backend"], valid)
    self.assertEqual(_normalize_ai_tagging({"hardware_backend": "NVIDIA"})["hardware_backend"], "nvidia")
    self.assertEqual(_normalize_ai_tagging({"hardware_backend": "rocm"})["hardware_backend"], "auto")

  def test_parse_requirements_edge_cases(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      req_path = os.path.join(td, "requirements.txt")
      with open(req_path, "w", encoding="utf-8-sig") as f:
        f.write(
          "\n".join(
            ["# top comment", "  ", "pkg-a>=1.0", "pkg-b>=2.0   # NO-DEPS skip bloat",
              "git+https://example.com/repo.git#egg=my_pkg", "pkg-c==3.0  # regular note", "pkg-d>=4.0 # no-deps"]
          )
        )
      normal, no_deps = bootstrap.parse_requirements_file(req_path)
      self.assertEqual(normal, ["pkg-a>=1.0", "git+https://example.com/repo.git#egg=my_pkg", "pkg-c==3.0"])
      self.assertEqual(no_deps, ["pkg-b>=2.0", "pkg-d>=4.0"])

  def test_install_requirements_splits_no_deps_and_fallback_and_prune(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      req_path = os.path.join(td, "requirements.txt")
      with open(req_path, "w", encoding="utf-8") as f:
        f.write("numpy>=2.0\nonnxruntime-directml>=1.19.0  # no-deps\n")

      calls: list[list[str]] = []

      def _fake_run(cmd, cwd, log_cb=None, env=None):  # noqa: ANN001
        calls.append(list(cmd))
        # 故障注入：首次安装 --no-deps 失败，验证自动回退官方 PyPI
        if "--no-deps" in cmd and "https://pypi.org/simple" not in cmd:
          raise RuntimeError("mirror timeout")
        return ""

      with (patch.object(bootstrap, "_run_cmd", side_effect=_fake_run),
        patch.object(bootstrap, "_find_installed_packages", return_value=["sympy", "lxml"])):
        res = bootstrap.install_requirements_file("fake_python.exe", req_path, td, log_cb=lambda _m: None)

      self.assertEqual(res["normal"], ["numpy>=2.0"])
      self.assertEqual(res["no_deps"], ["onnxruntime-directml>=1.19.0"])
      self.assertEqual(res["pruned"], ["sympy", "lxml"])
      self.assertEqual(len(calls), 4)
      self.assertIn("numpy>=2.0", calls[0])
      self.assertNotIn("--no-deps", calls[0])
      self.assertIn("--no-deps", calls[1])
      self.assertIn("https://pypi.org/simple", calls[2])
      self.assertEqual(calls[3], ["fake_python.exe", "-m", "pip", "uninstall", "-y", "sympy", "lxml"])

  def test_prune_retired_skips_when_empty_and_tolerates_uninstall_error(self) -> None:
    logs: list[str] = []
    with (patch.object(bootstrap, "_find_installed_packages", return_value=[]),
      patch.object(bootstrap, "_run_cmd") as mock_run):
      self.assertEqual(bootstrap.prune_retired_packages("py.exe", cwd=".", log_cb=logs.append), [])
      mock_run.assert_not_called()

    with (patch.object(bootstrap, "_find_installed_packages", return_value=["aiofiles"]),
      patch.object(bootstrap, "_run_cmd", side_effect=RuntimeError("locked"))):
      self.assertEqual(bootstrap.prune_retired_packages("py.exe", cwd=".", log_cb=logs.append), [])
    self.assertTrue(any("警告" in msg for msg in logs))

  def test_create_test_env_delegates_to_bootstrap_without_pruning(self) -> None:
    with patch.object(bootstrap, "install_requirements_file") as mock_install:
      create_test_env._pip_install_with_fallback("venv_py", "req.txt", "cwd_dir", log_cb=lambda _m: None)
      mock_install.assert_called_once()
      _, kwargs = mock_install.call_args
      self.assertFalse(kwargs["prune_retired"])

class TestEhentaiStdlibHtmlParser(unittest.TestCase):
  def test_no_lxml_imported_by_parser(self) -> None:
    src = inspect.getsource(eh_parser)
    self.assertNotIn("from lxml", src)
    self.assertNotIn("import lxml", src)
    self.assertNotIn("lxml", eh_parser.__dict__)

  def test_parse_favorites_page_edges_and_script_isolation(self) -> None:
    html_doc = """
        <!doctype html>
        <html>
          <head>
            <script>var fake = '<a href="https://e-hentai.org/g/999999/deadbeef/"><div class="glink">Fake</div></a>';</script>
          </head>
          <body>
            <div class="fp active" onclick="document.location='https://e-hentai.org/favorites.php?favcat=0'">
              <div>12</div><div class="i"/><div>Alpha &amp; Beta</div>
            </div>
            <div class="fp" onclick="document.location='https://e-hentai.org/favorites.php?favcat=1'">
              <div>3</div><div class="i"></div><div>Two&#39;s Set</div>
            </div>
            <div class="fp"><div>7</div><div class="i"/><div>No Onclick</div></div>
            <a href="https://e-hentai.org/g/1001/abcdef01/"><span class="glink wrap">First &amp; Title</span></a>
            <a href="https://e-hentai.org/g/1001/abcdef01/">Duplicate</a>
            <a href="https://e-hentai.org/g/1002/01234567/">Plain Anchor Title</a>
            <a id="dnext" href="?favcat=0&amp;next=200">Next</a>
            <a id="unext" href="#">Ignored</a>
          </body>
        </html>
        """
    parsed = eh_parser.parse_favorites_page(html_doc, "https://e-hentai.org")
    self.assertEqual(parsed["favcat_names"][0], "Alpha & Beta")
    self.assertEqual(parsed["favcat_counts"][0], 12)
    self.assertEqual(parsed["favcat_names"][1], "Two's Set")
    self.assertEqual(parsed["favcat_counts"][1], 3)
    # 第三个 .fp 缺 onclick，按序号 cat_idx=2 回退赋值
    self.assertEqual(parsed["favcat_names"][2], "No Onclick")
    self.assertEqual(parsed["favcat_counts"][2], 7)
    self.assertEqual([g["gid"] for g in parsed["galleries"]], ["1001", "1002"])
    self.assertEqual(parsed["galleries"][0]["title"], "First & Title")
    self.assertEqual(parsed["galleries"][1]["title"], "Plain Anchor Title")
    self.assertEqual(parsed["next_url"], "https://e-hentai.org?favcat=0&next=200")
    self.assertIsNone(
      eh_parser.parse_favorites_page('<a id="unext" href="#">End</a>', "https://e-hentai.org")["next_url"])

  def test_parse_gallery_page_malformed_tables_and_archiver(self) -> None:
    html_gal = """
        <html><body>
          <h1 id="gn">Sample &amp; Gallery</h1>
          <h1 id="gj">サンプル</h1>
          <div id="gdc"><div class="cs">Doujinshi</div></div>
          <div id="gdn"><a href="#">UploaderX</a></div>
          <div id="gd1"><div style="width:250px;background:transparent url('https://ehgt.org/t/cover.jpg') 0 0 no-repeat"></div></div>
          <div id="gdd"><table><tr><td>Posted:<td>2025-01-02 03:04<tr><td>Length:<td>42 pages</table></div>
          <div id="gd5"><a onclick="return popUp('https://e-hentai.org/archiver.php?gid=500&amp;token=a1b2&amp;or=500--key123',480,320)">Archive</a></div>
          <div id="taglist"><table>
            <tr><td>artist:<td><a>alice</a><a>bob</a>
            <tr><td><td><a>untagged_ns</a>
          </table></div>
          <div id="gdt">
            <a href="https://e-hentai.org/s/ff02/500-2">2</a>
            <a href="https://e-hentai.org/s/ff01/500-1">1</a>
            <a href="https://e-hentai.org/s/ff01/500-1">1-dup</a>
          </div>
          <table class="ptt"><tr><td><a href="?p=0">1</a></td><td><a href="?p=1">&gt;</a></td></tr></table>
        </body></html>
        """
    parsed = eh_parser.parse_gallery_page(html_gal, "https://e-hentai.org")
    self.assertEqual(parsed["title"], "Sample & Gallery")
    self.assertEqual(parsed["title_jpn"], "サンプル")
    self.assertEqual(parsed["category"], "Doujinshi")
    self.assertEqual(parsed["uploader"], "UploaderX")
    self.assertEqual(parsed["total_pages"], 42)
    self.assertGreater(parsed["posted_at"], 0)
    self.assertEqual(parsed["cover_url"], "https://ehgt.org/t/cover.jpg")
    self.assertEqual(parsed["tags"],
      [{"namespace": "artist", "name": "alice", "translated_name": ""}, {"namespace": "artist", "name": "bob", "translated_name": ""}, {"namespace": "misc", "name": "untagged_ns", "translated_name": ""}])
    self.assertEqual(parsed["pages"],
      [(1, "https://e-hentai.org/s/ff01/500-1"), (2, "https://e-hentai.org/s/ff02/500-2")])
    self.assertEqual(parsed["next_url"], "https://e-hentai.org?p=1")
    self.assertEqual(parsed["archiver_key"], "500--key123")
    self.assertEqual(parsed["archiver_url"], "https://e-hentai.org/archiver.php?gid=500&token=a1b2&or=500--key123")

  def test_parse_gallery_page_ptt_last_cell_without_link_returns_none(self) -> None:
    html_last = """
        <html><body>
          <h1 id="gn">Last</h1>
          <table class="ptt"><tr><td><a href="?p=0">1</a></td><td class="ptdd">&gt;</td></tr></table>
        </body></html>
        """
    parsed = eh_parser.parse_gallery_page(html_last, "https://e-hentai.org")
    self.assertIsNone(parsed["next_url"])

  def test_parse_image_viewer_page_and_fault_injection(self) -> None:
    html_img = """
        <html><body>
          <img id="img" src="https://img.example.org/h/123.jpg?a=1&amp;b=2">
          <a id="loadfail" onclick="return nl(&#39;1234-5678&#39;)">reload</a>
        </body></html>
        """
    parsed = eh_parser.parse_image_viewer_page(html_img)
    self.assertEqual(parsed["image_url"], "https://img.example.org/h/123.jpg?a=1&b=2")
    self.assertEqual(parsed["nl_token"], "1234-5678")

    html_fallback = '<img id="img" src="https://img.example.org/1.png"><script>nl("abcd-99")</script>'
    self.assertEqual(eh_parser.parse_image_viewer_page(html_fallback)["nl_token"], "abcd-99")

    with self.assertRaises(eh_parser.EHQuotaExhaustedError):
      eh_parser.parse_image_viewer_page('<img id="img" src="https://ehgt.org/g/509.gif">')
    with self.assertRaises(eh_parser.EHBanError):
      eh_parser.parse_image_viewer_page("Your IP address has been temporarily banned.")
    with self.assertRaises(eh_parser.EHAuthError):
      eh_parser.parse_image_viewer_page("This page requires you to log on.")

if __name__ == "__main__":
  unittest.main()
