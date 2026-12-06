"""Regression tests for the 2026-12-06 UX polish pass.

Covers: antimeridian longitude wrapping in every tangent-plane generator,
invalid (zero/negative) ranks never bucketing as winners, clean CLI errors
(no tracebacks), spreadsheet formula neutralisation in CSV exports, and a
dossier legend that matches the dense 30-step palette actually drawn.
All cases are offline and synthetic; no provider calls.
"""
import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


def run_cli(*args):
    return subprocess.run(
        [sys.executable, *[str(a) for a in args]],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )


class AntimeridianWrapTests(unittest.TestCase):
    def assert_all_longitudes_valid(self, points, key="lng"):
        self.assertTrue(points)
        for point in points:
            lng = point[key] if isinstance(point, dict) else getattr(point, key)
            self.assertGreaterEqual(lng, -180.0, point)
            self.assertLessEqual(lng, 180.0, point)

    def test_hex_origins_wrap_east_of_antimeridian(self):
        from hex_sampling import hex_origins
        points = hex_origins(0.0, 179.99, 5.0, 2.0)
        self.assert_all_longitudes_valid(points)
        self.assertTrue(any(p["lng"] < -179.0 for p in points), points)

    def test_hex_origins_wrap_west_of_antimeridian(self):
        from hex_sampling import hex_origins
        points = hex_origins(0.0, -179.99, 5.0, 2.0)
        self.assert_all_longitudes_valid(points)
        self.assertTrue(any(p["lng"] > 179.0 for p in points), points)

    def test_radial_origins_wrap(self):
        from radius_sampling import radial_origins
        points = radial_origins(0.0, 179.99, 5.0, 0.5)
        self.assert_all_longitudes_valid(points)
        self.assertTrue(any(p["lng"] < -179.0 for p in points), points)

    def test_lattice_plan_wraps(self):
        from lattice_sampling import lattice_plan
        source = {
            "target_business": {"name": "Example", "lat": 0.0, "lng": 179.99},
            "query_selection": [{"query": "example service"}],
            "measurement_settings": {"depth": 20, "zoom": 14},
            "origins": [{"origin_id": "old", "lat": 0.0, "lng": 179.99}],
        }
        plan = lattice_plan(source, size=21, spacing_km=5.0)
        self.assert_all_longitudes_valid(plan["origins"])
        self.assertTrue(any(p["lng"] < -179.0 for p in plan["origins"]))

    def test_geogrid_plan_hex_lattice_wraps(self):
        from geogrid_plan import generate_hex_lattice
        points = generate_hex_lattice(0.0, 179.99, rings=3, radius_km=30.0)
        self.assert_all_longitudes_valid(points)
        self.assertTrue(any(p.lng < -179.0 for p in points), points)

    def test_radial_study_points_wrap(self):
        from radial_study import generate_radial_points
        points, _meta = generate_radial_points(0.0, 179.99)
        self.assert_all_longitudes_valid(points)
        self.assertTrue(any(p.lng < -179.0 for p in points), points)

    def test_interior_longitudes_unchanged(self):
        from hex_sampling import hex_origins
        points = hex_origins(40.0, -75.0, 5.0, 2.0)
        center = [p for p in points if p["origin_id"] == "hex_0_0"]
        self.assertEqual(center[0]["lng"], -75.0)


class InvalidRankTests(unittest.TestCase):
    def test_hex_rank_class_zero_and_negative_are_not_top3(self):
        from hex_sampling import rank_class
        self.assertEqual(rank_class(0), "not_found")
        self.assertEqual(rank_class(-1), "not_found")
        self.assertEqual(rank_class(1), "top3")
        self.assertEqual(rank_class(None), "not_found")

    def test_poc_rank_class_and_symbol_reject_non_positive(self):
        from local_heatmap_poc import rank_class, rank_symbol
        self.assertEqual(rank_class(0), "rank-none")
        self.assertEqual(rank_class(-3), "rank-none")
        self.assertEqual(rank_class(1), "rank-one")
        self.assertEqual(rank_symbol(0), " - ")
        self.assertEqual(rank_symbol(-1), " - ")

    def test_poc_metrics_ignore_non_positive_ranks(self):
        from local_heatmap_poc import GridPoint, PointResult, calculate_metrics
        point = GridPoint(row=0, col=0, lat=40.0, lng=-75.0, tag="r0c0")
        result = PointResult(point=point, rank=0, matched_item=None, top_items=[])
        metrics = calculate_metrics([result])
        self.assertEqual(metrics["found_points"], 0)
        self.assertEqual(metrics["top3_points"], 0)

    def test_web_cell_rgba_out_of_range_is_transparent(self):
        from strategy_report import _web_cell_rgba
        self.assertEqual(_web_cell_rgba("found", 0), (0, 0, 0, 0))
        self.assertEqual(_web_cell_rgba("found", -1), (0, 0, 0, 0))
        self.assertEqual(_web_cell_rgba("found", 31), (0, 0, 0, 0))
        self.assertEqual(_web_cell_rgba("found", 1)[:3], (0, 255, 255))
        self.assertEqual(_web_cell_rgba("found", 30)[3], round(255 * 0.02))


class CleanCliErrorTests(unittest.TestCase):
    def assert_clean_failure(self, proc):
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("error", (proc.stderr + proc.stdout).lower())

    def test_hex_sampling_invalid_latitude(self):
        self.assert_clean_failure(run_cli("tools/hex_sampling.py", "--lat", "999", "--lng", "0"))

    def test_hex_sampling_nan_latitude(self):
        self.assert_clean_failure(run_cli("tools/hex_sampling.py", "--lat", "nan", "--lng", "0"))

    def test_radius_sampling_negative_radius(self):
        self.assert_clean_failure(run_cli(
            "tools/radius_sampling.py", "--lat", "40", "--lng", "-75", "--radius-miles", "-1"))

    def test_competitive_export_missing_run_dir(self):
        self.assert_clean_failure(run_cli("tools/competitive_export.py", "--run-dir", "does-not-exist-xyz"))

    def test_bulk_runner_missing_prospects(self):
        self.assert_clean_failure(run_cli("tools/bulk_geogrid_runner.py", "--prospects", "does-not-exist.csv"))

    def test_bulk_runner_cost_cap_refusal_clean_exit(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            csv_path = Path(folder) / "prospects.csv"
            out_dir = Path(folder) / "runs"
            csv_path.write_text(
                "business_name,keyword,center_lat,center_lng\n"
                "Example Dental,dentist,40.0,-75.0\n",
                encoding="utf-8",
            )
            proc = run_cli(
                "tools/bulk_geogrid_runner.py",
                "--prospects", str(csv_path),
                "--output-root", str(out_dir),
                "--execute",
                "--diagnostic",
                "--confirm-cost-usd", "0.0001",
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("error: Refusing to execute", proc.stderr)
            self.assertIn("--confirm-cost-usd", proc.stderr)

    def test_lattice_sampling_missing_plan(self):
        self.assert_clean_failure(run_cli(
            "tools/lattice_sampling.py", "--source-plan", "does-not-exist.json", "--output", "out.json"))

    def test_hex_demo_help(self):
        proc = run_cli("tools/hex_demo.py", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage", proc.stdout.lower())

    def test_hex_sampling_valid_still_outputs_json(self):
        proc = run_cli("tools/hex_sampling.py", "--lat", "40", "--lng", "-75",
                       "--radius-miles", "5", "--spacing-miles", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"locations"', proc.stdout)


class CsvFormulaTests(unittest.TestCase):
    def test_normalized_csv_neutralises_formulas(self):
        from bulk_geogrid_runner import normalized_csv
        rows = [{
            "business_name": "=2+2", "keyword": "+pizza", "location_label": "  @SUM(1)",
            "target_domain": "-evil.example", "center_lat": 40.0, "center_lng": -75.0,
        }, {
            "business_name": "Honest Pizza", "keyword": "pizza",
            "location_label": "Austin, TX", "target_domain": "honest.example",
            "center_lat": 30.0, "center_lng": -97.0,
        }]
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder) / "out.csv"
            normalized_csv(path, rows)
            with path.open(newline="", encoding="utf-8") as handle:
                written = list(csv.DictReader(handle))
        self.assertEqual(written[0]["business_name"], "'=2+2")
        self.assertEqual(written[0]["keyword"], "'+pizza")
        self.assertEqual(written[0]["location_label"], "'  @SUM(1)")
        self.assertEqual(written[0]["target_domain"], "'-evil.example")
        self.assertEqual(written[0]["center_lng"], "-75.0")
        self.assertEqual(written[1]["business_name"], "Honest Pizza")


class ReadingGuideTests(unittest.TestCase):
    def test_reading_guide_does_not_claim_every_dot_is_numbered(self):
        # Dense dossier markers carry color only; sparse markers print numbers.
        from decision_brief import build
        model = {"lanes": [{"query_id": "q1", "query": "pizza",
                            "metrics": {"measured": 0, "top3": 0, "top10": 0, "excluded": 0}}]}
        guide = build(model)["reading_guide"]
        self.assertNotIn("Its number is the listing position", guide)
        self.assertIn("color shows the listing position", guide)


class DossierLegendTests(unittest.TestCase):
    def test_sparse_legend_has_no_cyan_swatch_it_never_draws(self):
        from strategy_report import legend_items
        sparse = legend_items()
        self.assertNotIn("#00FFFF", [color for _label, color, _h in sparse])
        self.assertIn(("Ranks 1–3", "#00FF00", False), sparse)

    def test_dense_legend_matches_thirty_step_palette(self):
        from strategy_report import legend_items
        dense = legend_items(dense=True)
        by_label = {label: color for label, color, _h in dense}
        self.assertEqual(by_label.get("Rank 1"), "#00FFFF")
        self.assertEqual(by_label.get("Rank 10"), "#FFFF00")
        self.assertEqual(by_label.get("Rank 11"), "#FF0000")
        # The old misleading bucket must not describe dense maps.
        self.assertNotIn("Ranks 1–3", by_label)
        self.assertIn("Not returned", by_label)


if __name__ == "__main__":
    unittest.main()
