"""Regression tests for Incident snapshot replacement using the DuckDB CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import seed


ROOT = Path(__file__).resolve().parent
STORE = ROOT / "support_metric_store"
ENTITY = STORE / "service_delivery" / "Incident"


class IncidentPipelineTests(unittest.TestCase):
    def setUp(self):
        self.duckdb = shutil.which("duckdb")
        if self.duckdb is None:
            self.fail("DuckDB CLI is required on PATH")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "test.duckdb"
        ddl = "\n".join(
            path.read_text().format(TARGET_CATALOG=seed.TARGET_SCHEMA)
            for path in sorted((ENTITY / "Schema").glob("*.sql"))
        )
        self.execute(seed.ddl() + ddl)
        self.execute(
            f"""
INSERT INTO {seed.SOURCE_SCHEMA}.incidents VALUES
    (1, 10, 100, 1000, 'resolved', 'normal',
     '2026-01-01', '2026-01-02', '2026-01-02', false),
    (1, 10, 100, 1000, 'resolved', 'normal',
     '2026-01-01', '2026-01-02', '2026-01-02', false),
    (2, 10, 100, 1001, 'investigating', 'normal',
     '2026-01-02', '2026-01-02', NULL, false),
    (3, 20, 200, 2000, 'resolved', 'normal',
     '2026-01-02', '2026-01-02', '2026-01-02', true);
"""
        )

    def execute(self, sql, *, check=True):
        return subprocess.run(
            [self.duckdb, "-bail", "-json", str(self.database)],
            input=sql,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=check,
        )

    def pipeline_sql(self, cadence, snapshot):
        env = dict(
            os.environ,
            ENGINE="duckdb",
            SOURCE_ZONE="test",
            SNAPSHOT_DATE=snapshot,
        )
        return subprocess.run(
            [
                sys.executable,
                str(STORE / "common" / f"{cadence.lower()}_runner.py"),
                str(ENTITY / "Code" / f"Incident_Metrics_Snapshot_{cadence}.py"),
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout

    def snapshot_state(self, cadence, snapshot):
        states = {}
        for grain in ("Account", "Workspace", "User"):
            table = f"{seed.TARGET_SCHEMA}.Incident_{grain}_Metrics_Snapshot_{cadence}"
            keys = ["account_id"]
            if grain != "Account":
                keys.append(f"{grain.lower()}_id")
            fingerprint = ", ".join([*keys, "metric_name", "metric_value", "SOURCE_ZONE"])
            result = self.execute(
                f"""
SELECT COUNT(*) AS rows, CAST(SUM(metric_value) AS BIGINT) AS total,
       bit_xor(hash({fingerprint})) AS fingerprint
FROM {table}
WHERE SNAPSHOT_DATE = DATE '{snapshot}';
"""
            )
            states[grain] = json.loads(result.stdout)[0]
        return states

    def test_reruns_replace_snapshot_and_preserve_other_dates(self):
        for cadence in ("Daily", "Cumulative"):
            with self.subTest(cadence=cadence):
                self.execute(f"UPDATE {seed.SOURCE_SCHEMA}.incidents SET is_deleted = (incident_id = 3)")
                self.execute(self.pipeline_sql(cadence, "2026-01-01"))
                earlier = self.snapshot_state(cadence, "2026-01-01")
                sql = self.pipeline_sql(cadence, "2026-01-02")
                self.execute(sql)
                initial = self.snapshot_state(cadence, "2026-01-02")
                for state in initial.values():
                    self.assertEqual(state["total"], 2 if cadence == "Daily" else 3)
                self.execute(sql)
                self.assertEqual(self.snapshot_state(cadence, "2026-01-02"), initial)
                self.execute(f"UPDATE {seed.SOURCE_SCHEMA}.incidents SET is_deleted = true")
                self.execute(sql)
                for state in self.snapshot_state(cadence, "2026-01-02").values():
                    self.assertEqual(state["rows"], 0)
                self.assertEqual(self.snapshot_state(cadence, "2026-01-01"), earlier)

    def test_failed_load_rolls_back_snapshot_replacement(self):
        for cadence in ("Daily", "Cumulative"):
            with self.subTest(cadence=cadence):
                sql = self.pipeline_sql(cadence, "2026-01-02")
                self.execute(sql)
                initial = self.snapshot_state(cadence, "2026-01-02")
                broken = sql.replace(
                    "COUNT(DISTINCT incident_id)",
                    "COUNT(DISTINCT missing_incident_id)",
                    1,
                )
                result = self.execute(broken, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("missing_incident_id", result.stderr)
                self.assertEqual(self.snapshot_state(cadence, "2026-01-02"), initial)


if __name__ == "__main__":
    unittest.main()
