"""_comfy_ws 顶层 import requests / websocket,这两个只有云端容器装,CI 不装 —— 给测试补替身。

所有测试文件共用这一份。以前 test_core 和 test_fix_cloud 各补各的、补的东西还不一样,
换个收集顺序就有测试因为替身缺属性而失败(2026-12-22 agy 复审指出,已复现)。
"""
import importlib
import sys
import types


def _no_network(*a, **k):
    raise AssertionError("测试漏桩:真的要发网络请求了")


_NEEDED = {
    "requests": {"get": _no_network, "post": _no_network, "put": _no_network, "HTTPError": type("HTTPError", (OSError,), {})},
    "websocket": {"WebSocket": _no_network,
                  **{n: type(n, (Exception,), {}) for n in
                     ("WebSocketException", "WebSocketTimeoutException", "WebSocketConnectionClosedException")}},
}


def install():
    """装了真模块就用真的;没装、或别处已经放了残缺的替身,就把缺的属性补齐。可重复调用。"""
    for name, attrs in _NEEDED.items():
        try:
            mod = importlib.import_module(name)
        except ImportError:
            mod = sys.modules[name] = types.ModuleType(name)
        for k, v in attrs.items():
            if not hasattr(mod, k):
                setattr(mod, k, v)
