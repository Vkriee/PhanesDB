from httpx import Request as hRequest, Response as hResponse
from httpx._urls import URL
from httpx._types import (
    CookieTypes,
    HeaderTypes,
    QueryParamTypes,
    RequestContent,
    RequestData,
    RequestExtensions,
    RequestFiles,
)

import typing


class Request:
    def __init__(
        self,
        method: str,
        url: URL | str,
        callback: typing.Callable,
        exception_callback: typing.Callable | None = None,
        meta: typing.Mapping | None = None,
        largefile: bool = False,
        save_path: str | None = None,
        fallback_targets: list[tuple[str, str]] | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        extensions: RequestExtensions | None = None,
        stream: bool = False,
        follow_redirects: bool = True,
    ) -> None:
        self.request = hRequest(
            method,
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            content=content,
            data=data,
            files=files,
            json=json,
            extensions=extensions,
        )
        if not callable(callback):
            raise TypeError(f"需要一个可调用的对象,实际传递了{callback.__class__.__name__}")
        self._callback = callback

        if exception_callback is not None and not callable(exception_callback):
            raise TypeError(f"需要一个可调用的对象,实际传递了{exception_callback.__class__.__name__}")
        self._exception_callback = exception_callback

        if meta is not None and not isinstance(meta, typing.Mapping):
            raise TypeError(f"需要一个字典类型的对象,实际传递了{meta.__class__.__name__}")
        self._meta = dict(meta) if meta is not None else {}

        self.stream = stream
        self.follow_redirects = follow_redirects
        self._largefile = largefile
        self._save_path = save_path
        self._fallback_targets: list[tuple[str, str]] = list(fallback_targets or [])

    @property
    def save_path(self) -> str | None:
        return self._save_path

    @property
    def fallback_targets(self) -> list[tuple[str, str]]:
        return self._fallback_targets

    @property
    def largefile(self) -> bool:
        return self._largefile

    @property
    def exception_callback(self) -> typing.Callable | None:
        return self._exception_callback

    @property
    def callback(self) -> typing.Callable:
        return self._callback

    @property
    def meta(self) -> dict:
        return self._meta


class Response:
    def __init__(
        self,
        request: Request,
        response: hResponse,
        bytes_written: int | None = None,
        saved_path: str | None = None,
    ) -> None:
        self.request = request
        self.response = response
        self._meta = request.meta
        self.bytes_written = bytes_written
        self.saved_path = saved_path

    @property
    def meta(self) -> dict:
        return self._meta


class File:
    def __init__(self):
        pass
