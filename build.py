from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).parent
source = root / "addon"
version = next(line.split("=")[1].strip() for line in (source / "manifest.ini").read_text().splitlines() if line.startswith("version ="))
target = root / "dist" / f"fanfic-{version}.nvda-addon"
target.parent.mkdir(exist_ok=True)
with ZipFile(target, "w", ZIP_DEFLATED) as archive:
    for path in sorted(source.rglob("*")):
        if path.suffix in (".py", ".ini"):
            archive.write(path, path.relative_to(source))
print(target)
