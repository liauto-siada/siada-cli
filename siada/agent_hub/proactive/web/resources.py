"""Locate the single web resource tree in checkouts and distributions."""

from importlib import metadata
from pathlib import Path, PurePosixPath


def locate_public_directory() -> Path:
    """Find packaged web resources without consulting the working directory."""
    import siada

    package_root = Path(siada.__file__).parent.parent
    checkout = Path(siada.__file__).resolve().parent.parent
    if (checkout / "pyproject.toml").is_file():
        public = checkout / "siada_ui" / "public"
        if (public / "index.html").is_file():
            return public

    try:
        distribution = metadata.distribution("siada-cli")
    except metadata.PackageNotFoundError:
        distribution = None
    for entry in (distribution.files if distribution else None) or ():
        if PurePosixPath(str(entry).replace("\\", "/")) == PurePosixPath("siada_ui/public/index.html"):
            index = Path(distribution.locate_file(entry)).resolve()
            if index.is_file():
                return index.parent

    # Prebuilt venv tarballs may strip RECORD so distribution.files is None, and
    # Windows tarballs mount site-packages/siada as a junction into a hashed dir
    # while siada_ui/public lives directly under site-packages/.
    for root in (checkout, package_root):
        sibling_public = root / "siada_ui" / "public"
        if (sibling_public / "index.html").is_file():
            return sibling_public.resolve()
    raise FileNotFoundError("The installed package has no siada_ui/public/index.html")