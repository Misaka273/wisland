# -*- coding: utf-8 -*-
"""通过 Windows 连接配置读取当前 Wi-Fi 连接和信号格数。"""
from __future__ import annotations

import ctypes as ct
import sys
from contextlib import contextmanager
from functools import lru_cache
from uuid import UUID


class _GUID(ct.Structure):
    _fields_ = [("data1", ct.c_uint32), ("data2", ct.c_uint16), ("data3", ct.c_uint16),
                ("data4", ct.c_ubyte * 8)]


_STATICS = _GUID.from_buffer_copy(UUID("5074f851-950d-4165-9c15-365619481eea").bytes_le)
_PROFILE2 = _GUID.from_buffer_copy(UUID("e2045145-4c9f-400c-9150-7ec7d6e2888a").bytes_le)
_NETWORK_INFORMATION = "Windows.Networking.Connectivity.NetworkInformation"
_RPC_E_CHANGED_MODE = -2147417850

# Windows SDK 中 IInspectable 之后的 ABI 方法顺序。
_GET_CONNECTION_PROFILES = 6
_VECTOR_GET_AT, _VECTOR_SIZE = 6, 7
_GET_CONNECTIVITY_LEVEL = 7
_IS_WLAN, _GET_SIGNAL_BARS = 7, 11
_REFERENCE_VALUE = 6


@lru_cache(maxsize=1)
def _runtime():
    api = ct.WinDLL("combase")
    api.RoInitialize.argtypes = [ct.c_int]
    api.RoInitialize.restype = ct.c_long
    api.RoUninitialize.argtypes = []
    api.RoUninitialize.restype = None
    api.WindowsCreateString.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.POINTER(ct.c_void_p)]
    api.WindowsCreateString.restype = ct.c_long
    api.WindowsDeleteString.argtypes = [ct.c_void_p]
    api.WindowsDeleteString.restype = ct.c_long
    api.RoGetActivationFactory.argtypes = [ct.c_void_p, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p)]
    api.RoGetActivationFactory.restype = ct.c_long
    return api


def _check(result: int):
    if result < 0:
        raise OSError(f"WinRT HRESULT 0x{result & 0xffffffff:08x}")


def _method(interface: int, slot: int, restype, *argtypes):
    table = ct.cast(interface, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(restype, ct.c_void_p, *argtypes)(table[slot])


@contextmanager
def _owned(interface: int | None):
    try:
        yield interface
    finally:
        if interface:
            _method(interface, 2, ct.c_ulong)(interface)  # IUnknown.Release


def _read(interface: int, slot: int, out_type, *args):
    if not interface:
        raise OSError("Windows 未返回网络接口")
    method = _method(interface, slot, ct.c_long, *(type(arg) for arg in args), ct.POINTER(out_type))
    result = out_type()
    _check(method(interface, *args, ct.byref(result)))
    return result.value


def _profile_status(profile: int) -> tuple[bool, int | None]:
    # QueryInterface 获取 IConnectionProfile2，只读是否为 WLAN 和信号格数。
    with _owned(_read(profile, 0, ct.c_void_p, ct.pointer(_PROFILE2))) as details:
        if not _read(details, _IS_WLAN, ct.c_ubyte) or not _read(profile, _GET_CONNECTIVITY_LEVEL, ct.c_int):
            return False, None
        try:
            with _owned(_read(details, _GET_SIGNAL_BARS, ct.c_void_p)) as reference:
                bars = _read(reference, _REFERENCE_VALUE, ct.c_ubyte) if reference else None
        except OSError:
            bars = None
        return True, bars if bars is not None and 0 <= bars <= 5 else None


def _connected_profile(profiles: int) -> tuple[bool | None, int | None]:
    connected, incomplete = False, False
    strongest = None
    for index in range(_read(profiles, _VECTOR_SIZE, ct.c_uint32)):
        try:
            with _owned(_read(profiles, _VECTOR_GET_AT, ct.c_void_p, ct.c_uint32(index))) as profile:
                active, bars = _profile_status(profile)
        except OSError:
            incomplete = True
            continue
        connected |= active
        if bars is not None and (strongest is None or bars > strongest):
            strongest = bars
    return (None if incomplete and not connected else connected), strongest


def wifi_status() -> tuple[bool | None, int | None]:
    """取已连接状态与 0–5 格信号。读取失败或 Windows 未提供信号时返回 None。"""
    if sys.platform != "win32":
        return None, None
    try:
        api = _runtime()
        result = api.RoInitialize(1)  # RO_INIT_MULTITHREADED
        if result == _RPC_E_CHANGED_MODE:
            result = api.RoInitialize(0)  # 调用线程已在 STA 时沿用原单元
        _check(result)
        try:
            name = ct.c_void_p()
            _check(api.WindowsCreateString(_NETWORK_INFORMATION, len(_NETWORK_INFORMATION), ct.byref(name)))
            try:
                factory = ct.c_void_p()
                _check(api.RoGetActivationFactory(name, ct.byref(_STATICS), ct.byref(factory)))
                with _owned(factory.value) as statics:
                    with _owned(_read(statics, _GET_CONNECTION_PROFILES, ct.c_void_p)) as profiles:
                        return _connected_profile(profiles)
            finally:
                api.WindowsDeleteString(name)
        finally:
            api.RoUninitialize()
    except (OSError, AttributeError):
        return None, None
