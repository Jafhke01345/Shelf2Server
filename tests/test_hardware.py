import unittest
import unittest.mock as mock

from shelf2server import hardware


class HardwareTests(unittest.TestCase):
    def test_memory_is_unavailable_when_proc_file_is_missing(self):
        with mock.patch.object(hardware, "_read_text", return_value=""):
            result = hardware._linux_memory()
        self.assertEqual(result, {"total_bytes": None, "used_bytes": None, "percent": None})

    def test_memory_uses_available_memory(self):
        data = "MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\n"
        with mock.patch.object(hardware, "_read_text", return_value=data):
            result = hardware._linux_memory()
        self.assertEqual(result["total_bytes"], 1024000)
        self.assertEqual(result["used_bytes"], 614400)
        self.assertEqual(result["percent"], 60.0)

    def test_nvidia_parser_keeps_unavailable_values_as_none(self):
        output = "NVIDIA RTX 5090, 42, 15, 32768, 2048, 55\n"
        with mock.patch.object(hardware.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
             mock.patch.object(hardware, "_run", return_value=output):
            result = hardware._nvidia_gpus()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "NVIDIA RTX 5090")
        self.assertEqual(result[0]["utilization_percent"], 42.0)
        self.assertEqual(result[0]["temperature_c"], 55.0)

    def test_linux_cpu_counter_delta(self):
        monitor = hardware.HardwareMonitor()
        with mock.patch.object(hardware, "_linux_cpu_times", side_effect=[(100, 40), (200, 60)]):
            self.assertIsNone(monitor._sample_linux_cpu())
            self.assertEqual(monitor._sample_linux_cpu(), 80.0)

    def test_linux_cpu_counter_unavailable(self):
        with mock.patch.object(hardware, "_linux_cpu_times", return_value=None):
            self.assertIsNone(hardware.HardwareMonitor()._sample_linux_cpu())

    def test_no_nvidia_tool_means_no_gpu_reading(self):
        with mock.patch.object(hardware.shutil, "which", return_value=None):
            self.assertEqual(hardware._nvidia_gpus(), [])

    def test_snapshot_has_stable_top_level_schema(self):
        with mock.patch.object(hardware, "_nvidia_gpus", return_value=[]), \
             mock.patch.object(hardware, "_linux_temperatures", return_value=[]):
            result = hardware.HardwareMonitor().snapshot()
        self.assertEqual(set(result), {"system", "memory", "gpus", "temperatures", "storage"})
        self.assertIn("logical_cpu_count", result["system"])


if __name__ == "__main__":
    unittest.main()
