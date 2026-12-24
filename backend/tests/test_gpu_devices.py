import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import gpu_devices


class SystemGpuDiscoveryTests(unittest.TestCase):
    def test_windows_parser_returns_adapter_name_and_memory(self):
        output = json.dumps([
            {"Name": "Intel(R) UHD Graphics 620", "AdapterRAM": 1073741824},
            {"Name": "AMD Radeon R7 M460", "AdapterRAM": 2147483648},
        ])
        devices = gpu_devices._parse_windows_devices(output)
        self.assertEqual([item["name"] for item in devices], ["Intel(R) UHD Graphics 620", "AMD Radeon R7 M460"])
        self.assertEqual(devices[1]["memory_bytes"], 2147483648)
        self.assertEqual(devices[1]["id"], "GPU1")

    def test_linux_parser_keeps_display_controllers_and_ignores_other_devices(self):
        output = (
            '00:02.0 "VGA compatible controller" [0300]: "Intel Corporation" "UHD Graphics 620" [8086:5917]\n'
            '01:00.0 "3D controller" [0302]: "Advanced Micro Devices, Inc." "Radeon R7 M460" [1002:6900]\n'
            '00:14.0 "USB controller" [0c03]: "Intel Corporation" "USB 3.0 xHCI Controller" [8086:a12f]\n'
        )
        devices = gpu_devices._parse_linux_devices(output)
        self.assertEqual([item["name"] for item in devices], ["Intel Corporation UHD Graphics 620", "Advanced Micro Devices, Inc. Radeon R7 M460"])

    def test_detection_uses_system_inventory_not_llama_cpp(self):
        completed = SimpleNamespace(returncode=0, stdout=json.dumps({"Name": "AMD Radeon 530", "AdapterRAM": 2147483648}), stderr="")
        with (
            patch.object(gpu_devices.platform, "system", return_value="Windows"),
            patch.object(gpu_devices.shutil, "which", return_value="powershell.exe"),
            patch.object(gpu_devices.subprocess, "run", return_value=completed) as run,
        ):
            result = gpu_devices.detect_system_gpu_devices()
        self.assertTrue(result["available"])
        self.assertEqual(result["source"], "windows-cim")
        self.assertEqual(result["devices"][0]["name"], "AMD Radeon 530")
        self.assertIn("Get-CimInstance", run.call_args.args[0][-1])
        self.assertNotIn("--list-devices", run.call_args.args[0])

    def test_detection_returns_clear_status_when_command_times_out(self):
        with (
            patch.object(gpu_devices.platform, "system", return_value="Linux"),
            patch.object(gpu_devices.shutil, "which", return_value="/usr/bin/lspci"),
            patch.object(gpu_devices.subprocess, "run", side_effect=subprocess.TimeoutExpired("lspci", 8)),
        ):
            result = gpu_devices.detect_system_gpu_devices()
        self.assertFalse(result["available"])
        self.assertEqual(result["message"], "Graphics hardware detection timed out.")


if __name__ == "__main__":
    unittest.main()
