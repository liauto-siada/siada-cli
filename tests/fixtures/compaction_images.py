"""Small, deterministic image inputs without screenshots or external files."""

import base64
import random
from pathlib import Path

import pytest
from PIL import Image


def png_data_url(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


@pytest.fixture
def synthetic_images(tmp_path: Path) -> dict[str, Path]:
    paths = {name: tmp_path / f"synthetic-{name}.png" for name in ("flat", "detailed", "large")}
    size = (256, 256)
    Image.new("RGB", size, (20, 110, 180)).save(paths["flat"])
    Image.frombytes("RGB", size, random.Random(19).randbytes(3 * size[0] * size[1])).save(paths["detailed"])
    Image.new("RGB", (1024, 768), (20, 110, 180)).save(paths["large"])
    return paths