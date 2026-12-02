"""Integration checks: replay, repeatability, interrupted publication, exhaustion."""
import contextlib
import hashlib
import importlib.util
import io
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("prepare_data", ROOT / "scripts/prepare_data.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def hashes(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (root / "data").rglob("*") if p.is_file() and "/state/" not in p.as_posix()}


class DataFlowTests(unittest.TestCase):
    def test_reproducibility_and_replay(self):
        with tempfile.TemporaryDirectory(prefix="pas-dataset-check-") as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "config", root / "config")
            shutil.copytree(ROOT / "data", root / "data")
            with contextlib.redirect_stdout(io.StringIO()):
                # Offline rebuild must preserve every data file byte-for-byte.
                before = hashes(root)
                module.build(root)
                self.assertEqual(before, hashes(root))
                module.validate(root)
                for group, ext in (('meters','csv'), ('weather','json')):
                    for batch in (root / f'data/replay/{group}').glob(f'*.{ext}'):
                        (root / f'data/source/{group}' / batch.name).unlink(missing_ok=True)
                module.write_json(root / "data/state/publisher.json", {"last_published_date": "2026-09-30", "schema_version": "1.0"})
                self.assertEqual(module.read_json(root / "data/state/publisher.json")["last_published_date"], "2026-09-30")
                self.assertFalse((root / "data/source/meters/2026-10-01.csv").exists())
                module.publish(root)
                self.assertEqual(len(module.read_csv(root / "data/source/meters/2026-10-01.csv")), 90)
                after = hashes(root)
                module.publish(root, "2026-10-01")
                self.assertEqual(after, hashes(root))
                # Simulate interruption after publishing one source and before state update.
                p = root / "data/source/weather/2026-10-01.json"
                p.unlink()
                module.write_json(root / "data/state/publisher.json", {"last_published_date": "2026-09-30", "schema_version": "1.0"})
                module.publish(root, "2026-10-01")
                self.assertEqual(after, hashes(root))
                module.publish(root, "2026-10-07")
                self.assertEqual(len(list((root / "data/source/meters").glob("2026-*.csv"))), 7)
                exhausted = hashes(root)
                module.publish(root)
                self.assertEqual(exhausted, hashes(root))
                with self.assertRaises(ValueError):
                    module.publish(root, "2026-10-08")
                module.build(root)
                self.assertEqual(exhausted, hashes(root))
                module.validate(root)
                # Altered published data must be rejected rather than overwritten silently.
                (root / "data/source/meters/2026-10-01.csv").write_text("changed", encoding="utf-8")
                with self.assertRaises(ValueError):
                    module.publish(root, "2026-10-01")


if __name__ == "__main__":
    unittest.main()
