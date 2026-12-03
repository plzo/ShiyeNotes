"""Cleanup retries must be bounded and must not hide persistent errors."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tests.fs_helpers import cleanup_temporary

ROOT=Path(__file__).resolve().parents[1]


class CleanupTests(unittest.TestCase):
    def test_transient_directory_handle_retries_then_removes(self):
        temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        directory=Path(temp.name)
        (directory/'data').write_text('test',encoding='utf-8')
        real=__import__('os').rmdir
        attempts=[]
        def transient(path,*args,**kwargs):
            if str(path)==str(directory) and not attempts:
                attempts.append(path)
                raise PermissionError('temporary directory lock')
            return real(path,*args,**kwargs)
        with patch('os.rmdir',side_effect=transient):
            cleanup_temporary(temp)
        self.assertEqual(len(attempts),1)
        self.assertFalse(directory.exists())


if __name__=='__main__':unittest.main()
