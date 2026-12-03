"""Bounded cleanup retries for transient Windows directory handles in GUI tests."""
import shutil
import threading
from pathlib import Path


def cleanup_temporary(temporary):
    root = Path(temporary.name)
    def retry(function, path, exception):
        if isinstance(exception, FileNotFoundError):
            return
        if not isinstance(exception, PermissionError):
            raise exception
        for _ in range(20):
            threading.Event().wait(0.05)
            try:
                function(path)
                return
            except FileNotFoundError:
                return
            except PermissionError:
                pass
        raise exception
    if root.exists():
        shutil.rmtree(root, onexc=retry)
    # Detach TemporaryDirectory's finalizer only after successful removal.
    temporary.cleanup()
