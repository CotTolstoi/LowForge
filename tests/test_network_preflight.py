import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks.network_preflight import InfrastructureUnavailable, archive_interrupted, preflight


class NetworkPreflightTests(unittest.TestCase):
    def test_denied_socket_fails_before_upstream_and_records_invalid_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'preflight.json'
            with patch('benchmarks.network_preflight.socket.create_connection',side_effect=PermissionError(10013,'denied benchmark-secret-1234')),patch('benchmarks.network_preflight.request') as upstream:
                with self.assertRaises(InfrastructureUnavailable):preflight('http://127.0.0.1:1/v1','benchmark-secret-1234',SimpleNamespace(url='http://127.0.0.1:2/v1'),path)
                upstream.assert_not_called()
            self.assertIn('"success": false',path.read_text())
            self.assertNotIn('benchmark-secret-1234',path.read_text())

    def test_interrupted_capture_directory_is_preserved_without_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'run';path.mkdir();(path/'old-response.json').write_text('old')
            archive_interrupted(path,root)
            self.assertFalse(path.exists())
            preserved=list(root.glob('run-interrupted-*'))
            self.assertEqual(len(preserved),1)
            self.assertEqual((preserved[0]/'old-response.json').read_text(),'old')
            with self.assertRaises(ValueError):archive_interrupted(root.parent/'outside',root)


if __name__=='__main__':unittest.main()
