"""目录扫描组合入口 (core/db/scanner.py)。"""

from __future__ import annotations

import threading
from typing import Any, Callable

from .scanner_ehentai import _EhentaiScannerMixin
from .scanner_nested_gallery import scan_nested_gallery_folder as _scan_nested_gallery_folder
from .scanner_probe import _ScannerProbeMixin
from .scanner_standard import _StandardScannerMixin


class _ScannerMixin(_StandardScannerMixin, _EhentaiScannerMixin, _ScannerProbeMixin):
    """聚合标准目录扫描、两级图集扫描、多级可变深度图集扫描与批量媒体探测。"""

    def scan_nested_gallery_folder(
        self,
        source: str,
        library_root: str,
        *,
        probe_dimensions: bool = True,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        return _scan_nested_gallery_folder(
            self,
            source,
            library_root,
            probe_dimensions=probe_dimensions,
            progress_cb=progress_cb,
            stop_event=stop_event,
        )
