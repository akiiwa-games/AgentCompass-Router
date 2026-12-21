"""Windows TemporaryDirectory cleanup in the hermetic test runner."""
from contextlib import nullcontext
import os
from pathlib import Path
import tempfile

import pytest


@pytest.mark.skipif(os.name != 'nt', reason='Windows ERROR_DIR_NOT_EMPTY')
@pytest.mark.parametrize('nested, writer', [(False, None), (True, None), (True, 'inside'), (True, 'sibling')])
def test_tempdir_retries_rmdir_but_never_sweeps_a_new_file(monkeypatch, nested, writer):
    # Create a real Windows 145 after enumeration. A whole-tree retry would erase a live writer's file.
    rmdir = os.rmdir
    attempts = []

    def busy(path, **kwargs):
        if Path(path) == target:
            attempts.append(path)
            if len(attempts) == 1:
                late.touch()
                try:
                    return rmdir(path, **kwargs)
                finally:
                    if writer != 'inside':
                        late.unlink()
                    if writer == 'sibling':
                        (root / 'writer').touch()
        return rmdir(path, **kwargs)

    with tempfile.TemporaryDirectory() as parent, monkeypatch.context() as patch:
        with pytest.raises(OSError) if writer else nullcontext() as failure:
            with tempfile.TemporaryDirectory(dir=parent) as directory:
                root = Path(directory)
                target = root / 'nested' if nested else root
                target.mkdir(exist_ok=True)
                late = target / 'writer'
                (root / 'cache').touch()
                patch.setattr(os, 'rmdir', busy)
        if writer:
            blocked = root if writer == 'sibling' else target
            assert failure.value.winerror == 145 and Path(failure.value.filename) == blocked
            assert (blocked / 'writer').exists()
            assert 1 < len(attempts) <= 6
            if writer == 'sibling':
                assert not target.exists()
        else:
            assert len(attempts) == 2 and not root.exists()
