import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from link_fixtures import directory_link, make_symlink
from autoformalizer import lake_traces


def write_trace(path, *, schema="2025-09-10"):
    entry = b'{"message": "' + b"warning " * 2048 + b'", "level": "warning"}'
    log = b"[" + b",\n  ".join([entry] * 80) + b"]"
    data = (
        b'{"synthetic": false,\n "schemaVersion": "' + schema.encode() + b'",\n'
        b' "outputs": {"o": ["abcd.olean"]},\n "log":\n ' + log
        + b',\n "inputs": [["source", "2345"]],\n "depHash": "6789"}'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


class LakeTraceTests(unittest.TestCase):
    def test_archives_only_oversized_logs_and_preserves_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lake = root / "shared" / ".lake"
            project = root / "project"
            project.mkdir()
            lake.mkdir(parents=True)
            directory_link(project / ".lake", lake)
            trace = lake / "build/lib/lean/Example.trace"
            original = write_trace(trace)
            stamp = trace.stat().st_mtime_ns
            artifact = trace.with_suffix(".olean")
            artifact.write_bytes(b"compiled")
            ordinary = trace.with_name("Ordinary.trace")
            ordinary.write_bytes(b'{"log": ["small"], "depHash": "other"}')

            expected = json.loads(original)
            expected["log"] = []
            self.assertEqual(lake_traces.read_trace_metadata(trace), expected)
            self.assertEqual(trace.read_bytes(), original)
            backups = lake_traces.archive_oversized_trace_logs(project, root / "archives")
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)
            self.assertEqual(json.loads(trace.read_bytes()), expected)
            self.assertEqual(trace.stat().st_mtime_ns, stamp)
            self.assertEqual(artifact.read_bytes(), b"compiled")
            self.assertIn(b"small", ordinary.read_bytes())
            self.assertEqual(lake_traces.archive_oversized_trace_logs(project, root / "archives"), [])

    def test_preserves_linked_and_unrecognized_traces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / ".lake/build"
            unknown = build / "Unknown.trace"
            original = write_trace(unknown, schema="other")
            external = root / "External.trace"
            external_data = write_trace(external)
            make_symlink(build / "Linked.trace", external)

            self.assertEqual(lake_traces.archive_oversized_trace_logs(root, root / "archives"), [])
            self.assertEqual(unknown.read_bytes(), original)
            self.assertEqual(external.read_bytes(), external_data)
