"""Public Kit download and ZIP format checks. No signing material is needed."""
import os
from pathlib import Path
import runpy
import zipfile

import pytest

TOOL = Path(__file__).resolve().parents[1] / "releases/rationyx-mcp-v1.1.0/verify_kit.py"
kit = runpy.run_path(str(TOOL))


@pytest.mark.skipif(os.name != "posix", reason="Linux distribution")
def test_kit_expects_a_bounded_regular_download(tmp_path):
    read = kit["read_archive"]
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"sample")
    assert read(archive) == b"sample"
    link = tmp_path / "link"
    link.symlink_to(archive)
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    for path in (link, pipe, tmp_path):
        with pytest.raises(ValueError, match="regular archive"):
            read(path)
    for size in (0, 2_000_001):
        archive.write_bytes(b"x" * size)
        with pytest.raises(ValueError, match="archive size"):
            read(archive)


@pytest.mark.skipif(os.name != "posix", reason="Linux distribution")
def test_kit_rejects_repacked_entries_without_posix_file_types(tmp_path):
    archive = tmp_path / "other.zip"
    with zipfile.ZipFile(archive, "x") as z:
        for i in range(13):
            item = zipfile.ZipInfo(f"file-{i}")
            item.create_system = 0
            item.external_attr = 32
            z.writestr(item, b"public")
    with pytest.raises(ValueError, match="POSIX regular entries"):
        kit["verify"](archive, "0" * 64, "SHA256:" + "A" * 43)
