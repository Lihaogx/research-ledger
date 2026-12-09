from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_resources
import ingest
import inventory_probe as inventory
import probe
from tests.support import REPO


class CollectorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def packet(self, host, reports=None):
        stream = io.StringIO()
        with patch.object(probe, "REPORTS", reports or self.root), patch.object(probe, "discover", return_value=[]), \
                patch.object(host_resources, "sample", return_value={}), redirect_stdout(stream):
            probe.main(host)
        return json.loads(stream.getvalue())

    def test_predefined_dedup_and_candidate_timeout_isolation(self):
        ids = ("ph-tmlr-20261129","kg-tri-regime-20261126","graph-jepa-c011","congress-lora1-v22-20261129",
               "topograph-fleet-return-20261110","he-xuefeng-p3p5-spatial-20261130","graph-jepa-c010")
        for batch in ids:
            (self.root / (batch + ".json")).write_text("unreadable JSON")
        (self.root / "manual.json").write_text('{"status":"running"}')
        with patch.object(probe,"jepa",return_value={"status":"computed"}), \
                patch.object(inventory,"topograph_return",side_effect=subprocess.TimeoutExpired("systemctl",5)):
            packet = self.packet("247")
        self.assertEqual(set(packet["errors"]), {"topograph-fleet-return-20261110"})
        self.assertEqual(set(packet["observations"]), {"graph-jepa-c011","manual"})
        with patch.object(probe,"ph",return_value={}), patch.object(inventory,"spatial_acquisition",return_value={"done":9}):
            self.assertEqual(self.packet("59")["observations"]["he-xuefeng-p3p5-spatial-20261130"]["done"],9)

    def test_disappearing_file(self):
        good = self.root / "good.json"
        good.write_text("{}")
        with patch.object(Path, "glob",return_value=[self.root/"gone.json",good]):
            packet = self.packet("58")
        self.assertIn("gone",packet["errors"])
        self.assertIn("good",packet["observations"])

    def test_topograph_service_and_transient_errors(self):
        (self.root / "plans.json").write_text("[]")
        (self.root / "return-status.json").write_text('{"updated": 1}')
        with patch.object(inventory, "RETURN", self.root):
            result = subprocess.CompletedProcess([],0,stdout="LoadState=loaded\nActiveState=inactive\nMainPID=0\n")
            with patch.object(subprocess, "run",return_value=result):
                self.assertEqual(inventory.topograph_return()["stage"],"回收服务已停止")
            for error in (OSError(),subprocess.TimeoutExpired("systemctl",5)):
                with patch.object(subprocess, "run",side_effect=error):
                    self.assertEqual(inventory.topograph_return()["status"],"waiting")

    def test_spatial_files_failures_and_active_download(self):
        for group in ("clcd","viirs","dem"):
            (self.root/"inputs"/group).mkdir(parents=True)
        (self.root/"logs").mkdir()
        (self.root/"inputs"/"clcd"/"CLCD_v01_2020_albert.tif").touch()
        (self.root/"inputs"/"clcd"/"CLCD_v01_2021_albert.tif.part").write_bytes(b"1"*1048576)
        for name in ("N31E109.hgt.gz","N10E100.hgt.gz"):
            (self.root/"inputs"/"dem"/name).touch()
        (self.root/"logs"/"viirs.log").write_text("viirs FAILED /tmp/nightlights.average_viirs.v21_m_500m_s_20120101_20250904_go_epsg4326_v20250904.tif\n")
        (self.root/"logs"/"clcd.log").write_text("clcd FAILED /tmp/CLCD_v01_2020_albert.tif\n")
        with patch.object(inventory, "SPATIAL",self.root), patch.object(inventory, "acquisition_processes",return_value={"clcd"}):
            sample = inventory.spatial_acquisition()
        self.assertEqual((sample["done"],sample["failed"],sample["running"]), (2,1,1))
        tiles = {(y,x) for y0,y1,x0,x1 in inventory.DEM_BOUNDS for y in range(y0,y1) for x in range(x0,x1)}
        self.assertEqual(sample["total"], 15+12+len(tiles))
        self.assertIn("1 MiB",sample["signals"][0])
        self.assertTrue(any("1 个文件报告失败" in s for s in sample["signals"]))

    def test_jepa_failure_breakdown_and_sample_limit(self):
        base = self.root / "c011-20261130"
        state = base / "queue-state-247"
        failed = state / "failed"
        failed.mkdir(parents=True)
        messages = ["dependency_failed", "missing prerequisite artifact"] + ["exit 1"]*7
        (state/"status.json").write_text(json.dumps(dict(live=0,failed=9,pending=0,total=9,done=0,time=1)))
        with (base/"queue-247.jsonl").open("w") as queue:
            for i,reason in enumerate(messages):
                key = f"job{i}"
                queue.write(json.dumps({"id":key})+"\n")
                (failed/(key+".json")).write_text(json.dumps({"reason":reason}))
        with patch.object(probe,"JEPA",self.root):
            result = probe.jepa("247")
        for label in ("前置任务失败 1","前置产物缺失 1","直接失败 7"):
            self.assertIn(label,result["progress_summary"])
        self.assertEqual(sum(s.startswith("job") for s in result["signals"]),5)
        self.assertEqual(result["failed"],9)

    def test_proc_discovery_python_module_and_late_script(self):
        proc = self.root / "proc"
        proc.mkdir()
        (proc/"stat").write_text("btime 1000\n")
        cwd = self.root / "runs/work"
        cwd.mkdir(parents=True)
        for i,cmd in enumerate((["python3","-u","-m","example.training"],["python","-B","-u","-O","-E","late.py"])):
            task = proc / str(100+i)
            task.mkdir()
            (task/"cwd").symlink_to(cwd)
            (task/"cmdline").write_bytes("\0".join(cmd).encode())
            (task/"environ").touch()
            (task/"stat").write_text("100 (worker) S " + "1 "*20)
        def local(path):
            return proc if path == "/proc" else proc/"stat" if path == "/proc/stat" else Path(path)
        with patch.object(probe,"Path",side_effect=local), patch.object(probe,"HOME",self.root):
            result = probe.discover([str(cwd)], [])
        self.assertEqual({p["program"] for p in result},{"late.py","example.training"})

    def test_resource_schema_and_unavailable_process_query(self):
        cpu = {"cores":4,"percent":10,"load":[0.3,1,2]}
        mem = {"total_bytes":1024, "available_bytes":256, "used_bytes":768, "percent":75}
        gpu = [["0","GPU","20","1000","16000","41","GPU-uuid"]]
        def rows(query, columns):
            return gpu if columns == 7 else [["GPU-uuid","999999","/bin/python","1000"]]
        with patch.object(host_resources,"cpu_snapshot",return_value=cpu), patch.object(host_resources,"memory_snapshot",return_value=mem):
            with patch.object(host_resources,"nvidia_rows",side_effect=rows):
                result = host_resources.sample()
            ingest.validate_resources(result)
            proc = result["gpus"][0]["processes"][0]
            self.assertEqual((proc["pid"],proc["used_mib"],proc["program"]),(999999,1000,"python"))
            with patch.object(host_resources,"nvidia_rows",side_effect=[gpu,OSError("unavailable")]):
                result = host_resources.sample()
            self.assertIsNone(result["gpus"][0]["processes"])
            self.assertTrue(result["errors"])
