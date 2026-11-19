# -*- coding: utf-8 -*-
"""通过 Core Audio 识别已连接的耳机，并读 Windows 缓存的设备电量。"""
from __future__ import annotations

import ctypes
import re
from ctypes import wintypes as W
from uuid import UUID

from PySide6 import QtCore

from wisland.core.bg import init as init_bg, run_bg


_HEADSET_NAME = re.compile(r"\b(?:headphones?|headsets?|earbuds?|earphones?)\b|耳机|耳麦", re.I)
_HEADSET_FORM_FACTORS = {3, 5}  # EndpointFormFactor.Headphones / Headset
_AUDIO_ENDPOINT_GUID = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e}"
_FRIENDLY_NAME_GUID = "{a45c254e-df1c-4efd-8020-67d146a850e0}"
_INTERFACE_NAME_GUID = "{026e516e-b814-414b-83cd-856d6fef4822}"
_SYSTEM_CONTAINER = "00000000-0000-0000-ffff-ffffffffffff"
_NO_CONTAINER = "00000000-0000-0000-0000-000000000000"


class _DevPropKey(ctypes.Structure):
    _fields_ = [("fmtid", ctypes.c_ubyte * 16), ("pid", W.DWORD)]


def _key(guid: str, pid: int) -> _DevPropKey:
    return _DevPropKey((ctypes.c_ubyte * 16).from_buffer_copy(UUID(guid).bytes_le), pid)


_CONTAINER_ID = _key("8c7ed206-3f8a-4827-b3ab-ae9e1faefc6c", 2)
_PARENT = _key("4340a6c5-93fa-4706-972c-7b648008a5a7", 8)
# 部分蓝牙驱动使用此设备属性提供 Windows 设置里显示的电量。
_BATTERY_LEVEL = _key("104ea319-6ee2-4701-bd47-8ddbf425bbe5", 2)

_cm = ctypes.WinDLL("cfgmgr32.dll")
_cm.CM_Locate_DevNodeW.argtypes = [ctypes.POINTER(W.DWORD), W.LPCWSTR, W.ULONG]
_cm.CM_Locate_DevNodeW.restype = W.DWORD
_cm.CM_Get_DevNode_PropertyW.argtypes = [W.DWORD, ctypes.POINTER(_DevPropKey), ctypes.POINTER(W.ULONG),
                                        ctypes.c_void_p, ctypes.POINTER(W.ULONG), W.ULONG]
_cm.CM_Get_DevNode_PropertyW.restype = W.DWORD
_cm.CM_Get_Device_ID_List_SizeW.argtypes = [ctypes.POINTER(W.ULONG), W.LPCWSTR, W.ULONG]
_cm.CM_Get_Device_ID_List_SizeW.restype = W.DWORD
_cm.CM_Get_Device_ID_ListW.argtypes = [W.LPCWSTR, W.LPWSTR, W.ULONG, W.ULONG]
_cm.CM_Get_Device_ID_ListW.restype = W.DWORD
_ole = ctypes.WinDLL("ole32.dll")
_ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole.CoTaskMemFree.restype = None
_GET_ENDPOINT_ID = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))


def _instance(instance_id: str) -> int | None:
    handle = W.DWORD()
    if instance_id and not _cm.CM_Locate_DevNodeW(ctypes.byref(handle), instance_id, 0):
        return handle.value
    return None


def _device_property(handle: int | None, key: _DevPropKey, *, size: int) -> tuple[int, bytes]:
    if handle is None:
        return 0, b""
    kind = W.ULONG()
    buf = ctypes.create_string_buffer(size)
    length = W.ULONG(size)
    status = _cm.CM_Get_DevNode_PropertyW(handle, ctypes.byref(key), ctypes.byref(kind),
                                          buf, ctypes.byref(length), 0)
    return (kind.value, buf.raw[:length.value]) if not status else (0, b"")


def _container(handle: int | None) -> str:
    kind, value = _device_property(handle, _CONTAINER_ID, size=16)
    if kind != 0x0D or len(value) != 16:  # DEVPROP_TYPE_GUID
        return ""
    guid = str(UUID(bytes_le=value))
    return "" if guid in (_SYSTEM_CONTAINER, _NO_CONTAINER) else guid


def _parent(handle: int | None) -> str:
    kind, value = _device_property(handle, _PARENT, size=512)
    return value.decode("utf-16-le", "replace").rstrip("\0") if kind == 0x12 else ""


def _battery(handle: int | None) -> int | None:
    kind, value = _device_property(handle, _BATTERY_LEVEL, size=4)
    if kind not in (0x03, 0x07) or len(value) != (1 if kind == 0x03 else 4):
        return None  # DEVPROP_TYPE_BYTE / DEVPROP_TYPE_UINT32
    level = int.from_bytes(value, "little")
    return level if level <= 100 else None


def _present_instances(enumerator: str) -> list[str]:
    flags = 0x101  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    length = W.ULONG()
    if _cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(length), enumerator, flags) or length.value <= 1:
        return []
    buf = ctypes.create_unicode_buffer(length.value)
    if _cm.CM_Get_Device_ID_ListW(enumerator, buf, length, flags):
        return []
    return [item for item in buf[:].split("\0") if item]


def _bluetooth_batteries(containers: set[str]) -> dict[str, int]:
    levels: dict[str, set[int]] = {}
    if containers:
        for bus in ("BTHENUM", "BTHLE", "BTHLEDEVICE", "BTHHFENUM"):
            for instance_id in _present_instances(bus):
                handle = _instance(instance_id)
                container = _container(handle)
                if container in containers:
                    level = _battery(handle)
                    if level is not None:
                        levels.setdefault(container, set()).add(level)
    # 同一设备的多个节点有时上报不同值，只有一致的数值才能作为整机电量。
    return {container: values.pop() for container, values in levels.items() if len(values) == 1}


def _is_headset(form: int | None, name: str, adapter_name: str, parent: str) -> bool:
    return (form in _HEADSET_FORM_FACTORS or bool(_HEADSET_NAME.search(f"{name} {adapter_name}"))
            # 该 USB 耳机的通用驱动把播放端点标记为扬声器。
            or (adapter_name.casefold() == "colorfire h10"
                and parent.casefold().startswith("usb\\vid_1b3f&pid_2008&")))


def _endpoint_id(endpoint) -> str:
    # 使用 IMMDevice::GetId 的原始输出指针，读取字符串后按文档释放 COM 内存。
    vtable = ctypes.cast(endpoint, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    address = ctypes.c_void_p()
    status = _GET_ENDPOINT_ID(vtable[5])(endpoint, ctypes.byref(address))
    try:
        if status < 0 or not address.value:
            raise OSError("无法获取音频端点 ID")
        return ctypes.wstring_at(address)
    finally:
        _ole.CoTaskMemFree(address)


def connected_headsets() -> list[dict]:
    """返回当前输出耳机。探测失败由调用方处理，电量缺失为 None。"""
    import comtypes

    comtypes.CoInitialize()
    try:
        return _read_endpoints()
    finally:
        comtypes.CoUninitialize()


def _read_endpoints() -> list[dict]:
    from _ctypes import COMError

    import comtypes
    from comtypes.automation import VT_LPWSTR, VT_UI4
    from pycaw.api.mmdeviceapi.depend import PROPERTYKEY
    from pycaw.pycaw import IMMDeviceEnumerator
    from pycaw.constants import CLSID_MMDeviceEnumerator

    def property_value(store, prop_key, value_type):
        value = store.GetValue(prop_key)
        try:
            return value.GetValue() if value.vt == value_type else None
        finally:
            value.clear()

    form_key = PROPERTYKEY(comtypes.GUID(_AUDIO_ENDPOINT_GUID), 0)
    name_key = PROPERTYKEY(comtypes.GUID(_FRIENDLY_NAME_GUID), 14)
    adapter_key = PROPERTYKEY(comtypes.GUID(_INTERFACE_NAME_GUID), 2)
    enumerator = comtypes.CoCreateInstance(
        CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    endpoints = enumerator.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    try:
        default_id = _endpoint_id(enumerator.GetDefaultAudioEndpoint(0, 1))
    except (COMError, OSError):
        default_id = ""

    devices: dict[str, tuple[bool, dict]] = {}
    direct_levels: dict[str, set[int]] = {}
    bluetooth_containers: set[str] = set()
    for index in range(endpoints.GetCount()):
        endpoint = endpoints.Item(index)
        endpoint_id = _endpoint_id(endpoint)
        store = endpoint.OpenPropertyStore(0)  # STGM_READ
        form = property_value(store, form_key, VT_UI4)
        name = property_value(store, name_key, VT_LPWSTR)
        adapter = property_value(store, adapter_key, VT_LPWSTR)
        name = name.strip() if isinstance(name, str) else ""
        adapter = adapter.strip() if isinstance(adapter, str) else ""
        handle = _instance("SWD\\MMDEVAPI\\" + endpoint_id)
        parent = _parent(handle)
        if not _is_headset(form, name, adapter, parent):
            continue

        parent_handle = _instance(parent)
        container = _container(handle) or _container(parent_handle)
        device_id = container or endpoint_id
        is_default = endpoint_id == default_id
        battery = _battery(handle)
        if battery is None:
            battery = _battery(parent_handle)
        previous = devices.get(device_id)
        if battery is not None:
            direct_levels.setdefault(device_id, set()).add(battery)
        if container and parent.upper().startswith("BTH"):
            bluetooth_containers.add(container)
        if previous is None or (is_default and not previous[0]):
            device = {"id": device_id, "name": adapter or name or "耳机", "battery": None}
            devices[device_id] = (is_default, device)

    batteries = _bluetooth_batteries(bluetooth_containers - direct_levels.keys())
    for device_id, (_is_default, device) in devices.items():
        levels = direct_levels.get(device_id)
        if levels is None:
            device["battery"] = batteries.get(device_id)
        elif len(levels) == 1:
            device["battery"] = next(iter(levels))
    return [device for _default, device in sorted(devices.values(),
            key=lambda item: (not item[0], item[1]["name"].casefold(), item[1]["id"]))]


class HeadsetService(QtCore.QObject):
    """后台读取音频端点。首次检测静默，断开在两次扫描中确认。"""

    updated = QtCore.Signal(list)
    connection_changed = QtCore.Signal(dict, bool)
    POLL_MS = 2500

    def __init__(self, parent=None):
        super().__init__(parent)
        self._timer = QtCore.QTimer(self, interval=self.POLL_MS, timeout=self._poll)
        self._epoch = 0
        self._busy = False
        self._snapshot: list[dict] | None = None
        self._missing: set[str] = set()

    def start(self):
        if self._timer.isActive():
            return
        init_bg()
        self._timer.start()
        self._poll()

    def stop(self):
        self._timer.stop()
        self._epoch += 1
        self._busy = False
        self._snapshot = None
        self._missing.clear()

    def _poll(self):
        if self._busy:
            return
        self._busy = True
        epoch = self._epoch
        run_bg(connected_headsets, on_done=lambda snapshot: self._receive(epoch, snapshot),
               on_error=lambda _error: self._receive(epoch, None))

    def _receive(self, epoch: int, snapshot: list[dict] | None):
        if epoch != self._epoch:
            return
        self._busy = False
        if snapshot is None:
            self._missing.clear()
            return
        old_snapshot = self._snapshot
        before = {device["id"]: device for device in (old_snapshot or [])}
        after = {device["id"]: device for device in snapshot}
        absent = before.keys() - after.keys()
        for device_id in absent - self._missing:
            after[device_id] = before[device_id]
        self._missing = set(absent)
        current = list(after.values())
        if old_snapshot == current:
            return
        self._snapshot = current
        self.updated.emit(current)
        if old_snapshot is None:
            return
        for device in old_snapshot:
            if device["id"] not in after:
                self.connection_changed.emit(device, False)
        for device in current:
            if device["id"] not in before:
                self.connection_changed.emit(device, True)
