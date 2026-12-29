"""Synthetic archived evidence for both supported macOS codec sets."""

import json
import unittest

import typesweep


MIB = typesweep.MIB


def fixture(major=27, go=True, modules=False, registry=False):
    optional = ("lzmesh", "lzraven")
    algorithms = ("lz4", "lzbitmap", "lzfse") + (optional if major >= 27 else ())
    groups = {}
    selected = [*typesweep.BUILD_LABELS, "source"]
    flags = {}
    if go:
        selected.append("go")
    if modules:
        selected.extend(["go_module_source", "go_module_zip"])
        flags["go_modules_requested"] = True
    if registry:
        selected.extend(["cargo_registry_source", "cargo_registry_crate"])
        flags["cargo_registry_requested"] = True
    for name in selected:
        full = name == "source"
        size = MIB // 2 if full else MIB
        sample = dict(method="full" if full else "stratified_midpoints", logical_bytes=size,
                      files_read=1, windows=1, alignment_bytes=MIB)
        rows = []
        for kib in (64, 128):
            blocks = size // (kib * 1024)
            for algorithm in algorithms:
                timing = dict(wall_seconds=0.01, mib_per_s=100 * size / MIB)
                rows.append(dict(block_kib=kib, algorithm=algorithm, blocks=blocks, logical_bytes=size,
                                 payload_bytes=size // 2, logical_per_payload_byte=2,
                                 raw_bytes=0, raw_blocks=0, zero_blocks=0, compressed_blocks=blocks,
                                 digest_bytes=blocks * 32, compressed_stream_bytes=size // 2 - blocks * 32,
                                 encode=timing.copy(), decode=timing.copy()))
        groups[name] = dict(source=dict(files=1, logical_bytes=size if full else 2 * MIB), sample=sample, rows=rows)
    return dict(groups=groups, verified=True, macos=str(major), sample_mib=1, go_cache_requested=go,
                builds=dict(files=8, logical_bytes=13 * MIB, skipped={}), **flags,
                unavailable={} if major >= 27 else dict.fromkeys(optional, "requires macOS 27"),
                model=dict(scope="payload_only_lower_bound", store_metadata_included=False,
                           layout="concatenated_regular_file_bytes", digest_bytes_per_compressed_block=32,
                           raw_fallback=True, zero_elision=True))


class TypeReportTests(unittest.TestCase):
    def test_ratios_speed_and_coverage(self):
        data = typesweep.collect(fixture())
        self.assertEqual(len(data["groups"]), 8)
        self.assertEqual(len(data["codecs"]), 5)
        self.assertEqual(data["builds"], {"files": 8, "logical_bytes": 13 * MIB})
        self.assertEqual(data["groups"][0]["rows"]["128"][0], {"ratio": 2, "encode": 100, "decode": 100})
        text = "\n".join(typesweep.markdown({"types": data}))
        for phrase in ("64 KiB blocks", "128 KiB blocks", "Go build cache", "storage metadata",
                       "LZRAVEN", "2.00× · 50 / 50"):
            self.assertIn(phrase, text)

    def test_older_macos_and_absent_optional_cache(self):
        data = typesweep.collect(fixture(26, go=False))
        self.assertEqual(data["codecs"], ["LZ4", "LZBITMAP", "LZFSE"])
        self.assertEqual(len(data["groups"]), 7)
        text = "\n".join(typesweep.markdown({"types": data}))
        self.assertNotIn("Go build cache", text)
        self.assertIn("require macOS 27", text)

    def test_zero_only_input_has_no_infinite_ratio(self):
        record = fixture()
        for row in record["groups"]["source"]["rows"]:
            row.update(zero_blocks=row["blocks"], compressed_blocks=0, compressed_stream_bytes=0,
                       digest_bytes=0, payload_bytes=0, logical_per_payload_byte=None)
        data = typesweep.collect(record)
        json.dumps(data, allow_nan=False)
        self.assertIn("All zeros", "\n".join(typesweep.markdown({"types": data})))

    def test_dependency_pairs_count_independently_of_build_inventory(self):
        for modules, registry in ((True, False), (False, True), (True, True)):
            with self.subTest(modules=modules, registry=registry):
                evidence = fixture(26, go=False, modules=modules, registry=registry)
                evidence["builds"] = dict(files=6, logical_bytes=12 * MIB)
                for entry in evidence["groups"].values():
                    entry["source"]["private_field"] = "private-name"
                data = typesweep.collect(evidence)
                self.assertEqual({g["id"] for g in data["groups"]}, set(evidence["groups"]))
                self.assertNotIn("private", json.dumps(data))
                text = "\n".join(typesweep.markdown({"types": data}))
                self.assertIn("as downloaded", text)
                self.assertIn("actual disk savings", text)
                self.assertIn("storage metadata", text)
                for label in ("Go module source (.go)", "Go module downloads (.zip)"):
                    self.assertEqual(text.count(label), 2 if modules else 0)
                for label in ("Cargo registry source (.rs)", "Cargo registry downloads (.crate)"):
                    self.assertEqual(text.count(label), 2 if registry else 0)

    def test_rejects_partial_unrequested_or_invalid_dependency_results(self):
        for edit in (
            lambda r: r["groups"].pop("go_module_zip"),
            lambda r: r["groups"].pop("cargo_registry_source"),
            lambda r: r.pop("cargo_registry_requested"),
            lambda r: r.update(go_modules_requested=False),
            lambda r: r.update(cargo_registry_requested="yes"),
            lambda r: r["groups"]["go_module_source"]["sample"].update(requested_mib=8),
            lambda r: r["groups"]["cargo_registry_crate"]["rows"][0].update(raw_bytes=-2, compressed_stream_bytes=2),
            lambda r: r["groups"]["go_module_zip"]["rows"][0].update(
                raw_bytes=1, raw_blocks=16, compressed_blocks=0, compressed_stream_bytes=0,
                digest_bytes=0, payload_bytes=1, logical_per_payload_byte=MIB),
            lambda r: r["groups"]["cargo_registry_crate"]["rows"][0].update(zero_logical_bytes=MIB),
            lambda r: r["groups"]["go_module_zip"]["rows"][0].update(logical_per_payload_byte=None),
            lambda r: r["groups"]["cargo_registry_source"]["rows"][0]["decode"].update(mib_per_s=float("inf")),
            lambda r: r.update(macos="27.private-host"),
        ):
            record = fixture(modules=True, registry=True)
            edit(record)
            with self.assertRaises(ValueError):
                typesweep.collect(record)

    def test_rejects_incomplete_and_misleading_evidence(self):
        for edit in (
            lambda r: r.update(verified=False),
            lambda r: r["groups"].pop("rlib"),
            lambda r: r["groups"]["o"]["rows"].pop(),
            lambda r: r["groups"]["go"]["rows"].append(r["groups"]["go"]["rows"][0]),
            lambda r: r["groups"]["a"]["sample"].update(logical_bytes=MIB + 1),
            lambda r: r["groups"]["dylib"]["rows"][0]["encode"].update(mib_per_s=9999),
            lambda r: r["groups"]["source"]["rows"][0].update(logical_per_payload_byte=100),
            lambda r: r["model"].update(store_metadata_included=True),
            lambda r: r["builds"].update(files=2),
            lambda r: r.update(macos="26.5"),
        ):
            record = fixture()
            edit(record)
            with self.assertRaises(ValueError):
                typesweep.collect(record)


if __name__ == "__main__":
    unittest.main()
