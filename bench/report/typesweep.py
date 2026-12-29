"""Small, validated summaries of file-type codec samples for the offline report."""

from math import isclose, isfinite
import re

MIB = 1024 ** 2
BUILD_LABELS = {
    "rlib": "Rust libraries (.rlib)",
    "rmeta": "Rust metadata (.rmeta)",
    "executable": "Executables",
    "dylib": "Dynamic libraries (.dylib)",
    "a": "Static libraries (.a)",
    "o": "Object files (.o)",
}
LABELS = {
    **BUILD_LABELS,
    "source": "Rust, Swift and TypeScript",
    "go": "Go build cache",
    "go_module_source": "Go module source (.go)",
    "go_module_zip": "Go module downloads (.zip)",
    "cargo_registry_source": "Cargo registry source (.rs)",
    "cargo_registry_crate": "Cargo registry downloads (.crate)",
}
OPTIONAL_GROUPS = {
    "go_cache_requested": ("go",),
    "go_modules_requested": ("go_module_source", "go_module_zip"),
    "cargo_registry_requested": ("cargo_registry_source", "cargo_registry_crate"),
}
SIZES = (64, 128)


def require(value, reason):
    if not value:
        raise ValueError(reason)


def summarize(row, size):
    unit = row["block_kib"] * 1024
    blocks = (size - 1) // unit + 1
    payload = row["payload_bytes"]
    fields = ("blocks", "compressed_blocks", "raw_blocks", "zero_blocks", "payload_bytes",
              "digest_bytes", "compressed_stream_bytes", "raw_bytes", "logical_bytes")
    require(all(type(row[k]) is int and row[k] >= 0 for k in fields)
            and row["logical_bytes"] == size and row["blocks"] == blocks
            and blocks == row["compressed_blocks"] + row["raw_blocks"] + row["zero_blocks"]
            and row["digest_bytes"] == 32 * row["compressed_blocks"]
            and (row["raw_blocks"] == 0) == (row["raw_bytes"] == 0)
            and (row["compressed_blocks"] == 0) == (row["compressed_stream_bytes"] == 0)
            and 0 <= payload == row["compressed_stream_bytes"] + row["raw_bytes"] + row["digest_bytes"] <= size
            and (payload > 0 or row["zero_blocks"] == blocks), "invalid type payload accounting")
    # Only the final block can be short. Every stored compressed stream must
    # save at least one byte after its checksum, otherwise the model uses raw.
    raw = row["raw_blocks"] * unit
    shortfall = blocks * unit - size
    packed = row["compressed_stream_bytes"] + row["digest_bytes"]
    require(row["raw_bytes"] in (raw, raw - shortfall)
            and row["compressed_stream_bytes"] >= row["compressed_blocks"]
            and packed <= row["compressed_blocks"] * (unit - 1),
            "inconsistent raw or compressed block sizes")
    if "zero_logical_bytes" in row:
        zeros = row["zero_logical_bytes"]
        full = row["zero_blocks"] * unit
        require(type(zeros) is int and zeros >= 0 and zeros in (full, full - shortfall)
                and packed + row["compressed_blocks"] <= size - row["raw_bytes"] - zeros
                and (row["compressed_blocks"] or row["raw_bytes"] + zeros == size),
                "inconsistent type zero accounting")
    ratio = row["logical_per_payload_byte"]
    require((payload and type(ratio) in (int, float) and isclose(ratio, size / payload))
            or (not payload and ratio is None),
            "incorrect type compression ratio")
    result = dict(ratio=ratio)
    for action in ("encode", "decode"):
        timing = row[action]
        wall = timing["wall_seconds"]
        require(type(wall) in (int, float) and isfinite(wall) and wall > 0
                and type(timing["mib_per_s"]) in (int, float) and isfinite(timing["mib_per_s"])
                and isclose(timing["mib_per_s"], size / MIB / wall),
                "invalid type codec timing")
        result[action] = timing["mib_per_s"]
    return result


def collect(record):
    model = record["model"]
    budget = record["sample_mib"]
    require(isinstance(record["macos"], str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", record["macos"]),
            "invalid macOS version")
    major = int(record["macos"].split(".")[0])
    require(record.get("schema", 1) == 1 and record["verified"] is True and major >= 26
            and type(budget) is int and budget > 0 and "go_cache_requested" in record
            and model["scope"] == "payload_only_lower_bound" and model["store_metadata_included"] is False
            and model["layout"] == "concatenated_regular_file_bytes" and model["digest_bytes_per_compressed_block"] == 32
            and model["zero_elision"] is True and model["raw_fallback"] is True, "unverified type sweep or unsupported model")
    optional = ("lzmesh", "lzraven")
    codecs = ("lz4", "lzbitmap", "lzfse") + (optional if major >= 27 else ())
    require(set(record["unavailable"]) == (set() if major >= 27 else set(optional)),
            "unexpected codec availability for this macOS version")
    expected = [*BUILD_LABELS, "source"]
    for flag, names in OPTIONAL_GROUPS.items():
        # The original schema only recorded the Go build cache switch.
        requested = record.get(flag, False)
        require(type(requested) is bool, "invalid file-type selection")
        if requested:
            expected.extend(names)
    require(set(record["groups"]) == set(expected), "incomplete file-type groups")
    grid = {(kib, codec) for kib in SIZES for codec in codecs}
    groups = []
    for key in expected:
        entry = record["groups"][key]
        sample, source = entry["sample"], entry["source"]
        total, files = source["logical_bytes"], source["files"]
        require(type(total) is int and type(files) is int and type(sample["files_read"]) is int,
                "invalid file-type inventory")
        size = min(total, budget * MIB)
        require(size > 0 and 0 < sample["files_read"] <= files and size == sample["logical_bytes"]
                and sample.get("requested_mib", budget) == budget
                and sample["method"] == ("full" if size == total else "stratified_midpoints")
                and sample["alignment_bytes"] == MIB and sample["windows"] == (size - 1) // MIB + 1,
                "inconsistent file-type coverage")
        rows = {(r["block_kib"], r["algorithm"]): r for r in entry["rows"]}
        require(len(rows) == len(entry["rows"]) and set(rows) == grid, "incomplete or duplicate file-type results")
        values = {str(kib): [summarize(rows[kib, codec], size) for codec in codecs] for kib in SIZES}
        groups.append(dict(id=key, label=LABELS[key], files=files, logical_bytes=total, sample_bytes=size, rows=values))
    builds = {k: record["builds"][k] for k in ("files", "logical_bytes")}
    for field in builds:
        require(type(builds[field]) is int and sum(g[field] for g in groups if g["id"] in BUILD_LABELS) <= builds[field],
                "file types exceed the complete build inventory")
    return dict(macos=record["macos"], builds=builds, sample_mib=budget, groups=groups,
                codecs=[codec.upper() for codec in codecs])


def markdown(data):
    types = data["types"]
    lines = [
        "<details>", "<summary>Compression by file type</summary>", "",
        f'The [file-type sweep](../bench/density/) sampled up to {types["sample_mib"]} MiB per group. '
        'Each cell gives **payload ratio · encode / decode MiB/s**. Files are concatenated within each group. '
        'The ratio divides sample bytes by payload bytes after zero holes, raw fallback and checksums. '
        'It excludes shared blocks, allocation rounding and storage metadata. '
        'Measure a mounted volume to determine actual disk savings. '
        'The codec timers exclude file access. Every decoded block matched the input.', ""]
    if any(group["id"] in ("go_module_zip", "cargo_registry_crate") for group in types["groups"]):
        lines += ["Dependency archives were sampled as downloaded. Unpacked source rows cover only the listed "
                  "extensions. These groups can contain different packages and sizes.", ""]
    if len(types["codecs"]) == 3:
        lines += ["LZMESH and LZRAVEN require macOS 27 or newer.", ""]
    for kib in SIZES:
        lines += [f"**{kib} KiB blocks**", "",
                  "| File type | Files | Input MiB | Sample MiB | " + " | ".join(types["codecs"]) + " |",
                  "| --- |" + " ---: |" * (3 + len(types["codecs"]))]
        for group in types["groups"]:
            cells = [group["label"], f'{group["files"]:,}', f'{group["logical_bytes"] / MIB:,.2f}',
                     f'{group["sample_bytes"] / MIB:,.2f}']
            for v in group["rows"][str(kib)]:
                ratio = f'{v["ratio"]:.2f}×' if v["ratio"] is not None else "All zeros"
                cells.append(f'{ratio} · {v["encode"]:,.0f} / {v["decode"]:,.0f}')
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    return lines + ["</details>", ""]
