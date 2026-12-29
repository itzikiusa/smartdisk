"""Small offline tests. These never start FFmpeg or a volume helper."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import run
import synthetic


class MediaFixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_encoder_choices(self):
        for encoders, choice in [("h264_videotoolbox libx264", "libx264"),
                                 ("h264_videotoolbox", "h264_videotoolbox")]:
            with patch("synthetic.subprocess.check_output", side_effect=["version\n", encoders]):
                self.assertEqual(synthetic.encoder_listing("ffmpeg"), ("version", choice))
        with patch("synthetic.subprocess.check_output", side_effect=["version\n", "libx264rgb"]):
            with self.assertRaises(ValueError):
                synthetic.encoder_listing("ffmpeg")

    def test_filter_inputs_and_seeds(self):
        for kind in ("h264", "png", "jpeg", "rgb"):
            def command(batch):
                return synthetic.encode_command("ffmpeg", kind, False, 17, batch, "libx264")

            args = command(0)
            self.assertEqual(args, command(0))
            self.assertEqual(args.count("-i"), 1)
            self.assertTrue(args[args.index("-i") + 1].startswith("testsrc2="))
            self.assertEqual(args[args.index("-threads:v") + 1], "1")
            self.assertIn("-n", args)
            if kind == "rgb":
                self.assertNotIn("-vf", args)
            else:
                self.assertIn("all_seed=17", args[args.index("-vf") + 1])
                self.assertIn("all_seed=18", command(1)[args.index("-vf") + 1])
        hardware = synthetic.encode_command("ffmpeg", "h264", True, 7, 0, "h264_videotoolbox")
        self.assertNotIn("-preset", hardware)

    def test_pack_is_seeded_and_decodable(self):
        paths = []
        for index, seed in enumerate((7, 7, 8)):
            folder = self.root / str(index)
            count, size = synthetic.generate(folder, None, "deflated_assets", True, seed, None)
            path = folder / "terrain.zip"
            paths.append(path)
            self.assertEqual((count, size), (1, path.stat().st_size))
        self.assertEqual(paths[0].read_bytes(), paths[1].read_bytes())
        self.assertNotEqual(paths[0].read_bytes(), paths[2].read_bytes())
        with zipfile.ZipFile(paths[0]) as archive:
            self.assertIsNone(archive.testzip())
            self.assertTrue(all(item.compress_type == zipfile.ZIP_DEFLATED for item in archive.infolist()))
            manifest = json.loads(archive.read("manifest.json"))
            tiles = [name for name in archive.namelist() if name.endswith(".rgba")]
            self.assertEqual(len(tiles), manifest["tiles"])
            for name in tiles:
                self.assertEqual(len(archive.read(name)), manifest["edge"] ** 2 * 4)
        with self.assertRaises(FileExistsError):
            synthetic.asset_pack(paths[0], 19, True)

    def test_missing_or_short_output_is_fatal(self):
        with patch("synthetic.subprocess.run"):
            with self.assertRaisesRegex(ValueError, "Missing"):
                synthetic.generate(self.root / "empty", "ffmpeg", "png", True, 7, None)

        def incomplete(args, cwd, **kwargs):
            (cwd / args[-1]).write_bytes(b"short")

        with patch("synthetic.subprocess.run", side_effect=incomplete):
            with self.assertRaisesRegex(ValueError, "frame count"):
                synthetic.generate(self.root / "rgb", "ffmpeg", "rgb", True, 7, None)
            with self.assertRaisesRegex(ValueError, "fixture size"):
                synthetic.generate(self.root / "small", "ffmpeg", "h264", False, 7, "libx264")

    def test_both_copies_share_one_reference_and_detect_one_byte_change(self):
        source = self.root / "generated"
        source.mkdir()
        (source / "a.png").write_bytes(b"abcd")
        (source / "b.png").write_bytes(b"efgh")
        sample, native = run.native_copy(self.root, source)
        self.assertEqual(native["files"], 2)
        self.assertEqual(native["logical_bytes"], 8)
        self.assertRegex(native["manifest_sha256"], r"^[a-f0-9]{64}$")
        device = self.root.stat().st_dev
        for name in ("first", "second"):
            folder = self.root / name
            folder.mkdir()
            sample.write(folder, device, 1)
            result = sample.verify(folder, device, 1)
            self.assertEqual(result["logical_bytes"], native["logical_bytes"])
            (folder / "set-1" / "0").write_bytes(b"abXd")
            with self.assertRaisesRegex(run.InvalidCorpus, "digest"):
                sample.verify(folder, device, 1)


class Measurement(unittest.TestCase):
    def test_signed_savings_include_entire_checkpoint(self):
        native = {"allocated_bytes": 8192, "logical_bytes": 6144}
        result = run.backing({"physical_bytes": 12288}, native)
        self.assertEqual(result["logical_per_physical_byte"], 0.5)
        self.assertEqual(result["saved_percent"], -50)
        self.assertEqual(result["saved_bytes"], -4096)
        self.assertEqual(run.backing({"physical_bytes": 4096}, native)["saved_percent"], 50)
        with self.assertRaises(run.InvalidCorpus):
            run.backing({"physical_bytes": 0}, native)

    def test_engine_and_geometry_guards(self):
        first = dict(engine="blood", engine_build="a" * 64, id="development", block_bytes=16384,
                     capacity_bytes=2 << 30, shared_blocks=False, codec="lzbitmap", mounted=True,
                     metrics={"errors": 0}, cleanup_pending=False, verification_required=False)
        second = dict(first, engine="rust", engine_build="b" * 64)
        builds, geometry = {}, {}
        run.validate(first, "blood", builds, geometry)
        run.validate(second, "rust", builds, geometry)
        for change in (dict(codec="lz4"), dict(block_bytes=4096), dict(shared_blocks=True),
                       dict(engine_build="c" * 64), dict(engine="blood"), dict(metrics={"errors": 1}),
                       dict(verification_required=True), dict(cleanup_pending=True)):
            with self.subTest(change=change), self.assertRaises(run.InvalidCorpus):
                run.validate(dict(second, **change), "rust", builds, geometry)
        with self.assertRaisesRegex(run.InvalidCorpus, "must differ"):
            run.validate(dict(first, engine="rust"), "rust", {"blood": first["engine_build"]}, geometry)


if __name__ == "__main__":
    unittest.main()
