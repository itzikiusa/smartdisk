"""Exercise the downloadable rules with an extracted SmartDisk inspector."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check(inspector, rules):
    document = json.loads(rules.read_bytes())
    require(not any("folder" in r for r in document["rules"]), "Preset contains a machine-specific folder")
    with tempfile.TemporaryDirectory(prefix="smartdisk-preset-") as workspace:
        root = Path(workspace).resolve()
        sample = root / "sample"
        cargo = sample / "target" / "debug"
        go = sample / "go-build" / "ab"
        active = cargo / "active"
        active.mkdir(parents=True)
        go.mkdir(parents=True)
        library = b"R" * 131072
        obj = b"G" * 65536
        (cargo / "library.rlib").write_bytes(library)
        (active / "library.RMETA").write_bytes(library)
        (go / "first-d").write_bytes(obj)
        (go / "second-d").write_bytes(obj)
        # These would all belong to an enabled cache without exclusions.
        for name in ("photo.JPG", "still.heic", "track.m4a", "intro.MP4", "art.png",
                     "src.crate", "debug.key", "credentials.p12", ".env"):
            (cargo / name).write_bytes(b"excluded")
        (go / "module.zip").write_bytes(b"excluded")

        def preview(path, *extensions):
            report = json.loads(subprocess.check_output(
                [inspector, "--rules", path, sample, *extensions], timeout=30))
            require(report["skipped"] == 0 and not report["indexFull"], "Preview skipped files")
            return report

        both = preview(rules, "go", "rust")
        rust_key = "rust-lzmesh-131072"
        go_key = "go-lzbitmap-65536"
        require(set(both["policies"]) == {rust_key, go_key}, "Expected Rust and Go policies")
        for key, size in ((rust_key, len(library)), (go_key, len(obj))):
            totals = both["policies"][key]
            require((totals["files"], totals["logical"], totals["repeated"]) == (2, 2 * size, size),
                    f"Incorrect selection or sharing for {key}")
        # Explicit Rust rules must not silently fall back to the builds profile.
        disabled = preview(rules, "go", "builds")
        require(disabled["policies"] == {go_key: both["policies"][go_key]}, "Disabled Rust rule matched")

        document["rules"].append(dict(folder=str(active), patterns=["rmeta"], action="volume",
                                      extension="rust", codec="lz4", blockKiB=32, deduplicate=False))
        changed = root / "override.json"
        changed.write_text(json.dumps(document))
        result = preview(changed, "go", "rust")["policies"]
        override = "rust-lz4-32768-separate"
        require(set(result) == {rust_key, go_key, override}, "Folder override missing")
        require(result[go_key] == both["policies"][go_key], "Unrelated policy changed")
        for key in (rust_key, override):
            row = result[key]
            require((row["files"], row["logical"], row["repeated"]) == (1, len(library), 0),
                    f"Folder isolation or sharing override failed for {key}")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve(strict=True))
