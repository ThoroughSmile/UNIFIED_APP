"""System-level graphics adapter discovery for custom inference engines."""
from __future__ import annotations
import json
import platform
import re
import shutil
import subprocess
from typing import Any


def _parse_windows_devices(output: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(output or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    entries = payload if isinstance(payload, list) else [payload]
    devices: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Name") or "").strip()
        if not name:
            continue
        item: dict[str, Any] = {"id": f"GPU{len(devices)}", "name": name}
        try:
            memory_bytes = int(entry.get("AdapterRAM") or 0)
        except (TypeError, ValueError, OverflowError):
            memory_bytes = 0
        if memory_bytes > 0:
            item["memory_bytes"] = memory_bytes
        devices.append(item)
    return devices


def _parse_linux_devices(output: str) -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    controller_types = ("vga compatible controller", "3d controller", "display controller")
    for line in str(output or "").splitlines():
        if not any(kind in line.casefold() for kind in controller_types):
            continue
        fields = re.findall(r'"([^"]*)"', line)
        name = " ".join(part.strip() for part in fields[2:4] if part.strip())
        devices.append({"id": f"GPU{len(devices)}", "name": name or line.strip()})
    return devices


def _parse_macos_devices(output: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(output or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    sections = payload.get("SPDisplaysDataType", []) if isinstance(payload, dict) else []
    devices: list[dict[str, Any]] = []
    for section in sections if isinstance(sections, list) else []:
        if not isinstance(section, dict):
            continue
        adapters = section.get("spdisplays_ndrvs")
        if not isinstance(adapters, list):
            adapters = [section]
        for adapter in adapters:
            if not isinstance(adapter, dict):
                continue
            name = str(adapter.get("sppci_model") or adapter.get("spdisplays_device-name") or section.get("sppci_model") or "").strip()
            if not name:
                continue
            item: dict[str, Any] = {"id": f"GPU{len(devices)}", "name": name}
            memory = adapter.get("spdisplays_vram") or adapter.get("spdisplays_vram_shared")
            if memory:
                item["memory"] = str(memory)
            devices.append(item)
    return devices


def _result(devices: list[dict[str, Any]], source: str, message: str | None = None) -> dict[str, Any]:
    return {
        "available": bool(devices), "devices": devices,
        "message": message if message is not None else (None if devices else "The operating system did not report any graphics adapters."),
        "source": source,
    }


def detect_system_gpu_devices() -> dict[str, Any]:
    """Query OS hardware inventory without depending on an inference-engine binary."""
    system = platform.system()
    if system == "Windows":
        executable = shutil.which("powershell.exe") or shutil.which("powershell")
        if not executable:
            return _result([], "windows-cim", "PowerShell is unavailable; graphics hardware could not be queried.")
        command = "$ErrorActionPreference = 'Stop'; Get-CimInstance -ClassName Win32_VideoController | Select-Object Name, AdapterRAM | ConvertTo-Json -Compress"
        source = "windows-cim"
        args = [executable, "-NoProfile", "-NonInteractive", "-Command", command]
        parser = _parse_windows_devices
        timeout = 15.0
    elif system == "Linux":
        executable = shutil.which("lspci")
        if not executable:
            return _result([], "linux-lspci", "lspci is not installed; graphics hardware could not be queried.")
        source = "linux-lspci"
        args = [executable, "-mm", "-nn"]
        parser = _parse_linux_devices
        timeout = 8.0
    elif system == "Darwin":
        executable = shutil.which("system_profiler") or "/usr/sbin/system_profiler"
        source = "macos-system-profiler"
        args = [executable, "-json", "SPDisplaysDataType"]
        parser = _parse_macos_devices
        timeout = 20.0
    else:
        return _result([], "unsupported", f"System GPU detection is not implemented for {system or 'this platform'}.")
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, shell=False, check=False)
    except subprocess.TimeoutExpired:
        return _result([], source, "Graphics hardware detection timed out.")
    except OSError as error:
        return _result([], source, f"Could not query graphics hardware: {error}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return _result([], source, detail[-1000:] or "The operating system could not query graphics hardware.")
    return _result(parser(result.stdout or ""), source)
