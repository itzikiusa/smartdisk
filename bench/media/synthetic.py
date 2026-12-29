"""Generate small nonpersonal media fixtures. No external files or network inputs."""
import json
import os
import random
import subprocess
import zipfile

MIB = 1024 * 1024
CASES = ("h264", "png", "jpeg", "deflated_assets", "rgb")
SUFFIX = {"h264": "mp4", "png": "png", "jpeg": "jpg", "rgb": "rgb"}


def encoder_environment():
    env = os.environ.copy()
    env.pop("FFREPORT", None)  # Prevent external log files, including during discovery.
    return env


def encoder_listing(ffmpeg):
    env = encoder_environment()
    version = subprocess.check_output([ffmpeg, "-version"], text=True, env=env).splitlines()[0]
    encoders = subprocess.check_output([ffmpeg, "-hide_banner", "-encoders"], text=True, env=env)
    for codec in ("libx264", "h264_videotoolbox"):
        if codec in encoders.split():
            return version, codec
    raise ValueError("FFmpeg requires the libx264 or h264_videotoolbox encoder")


def dimensions(kind, quick):
    if quick:
        return 320, 180
    return (1280, 720) if kind == "h264" else (1024, 768)


def encode_command(ffmpeg, kind, quick, seed, batch, encoder):
    width, height = dimensions(kind, quick)
    args = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-n", "-filter_threads", "1",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=24",
            "-map", "0:v:0", "-map_metadata", "-1", "-an", "-threads:v", "1"]
    if kind != "rgb":
        args += ["-vf", f"noise=alls=48:allf=t+u:all_seed={(seed + batch) % (2**31)}"]
    if kind == "h264":
        args += ["-c:v", encoder, "-pix_fmt", "yuv420p", "-g", "24"]
        if encoder == "libx264":
            args += ["-preset", "veryfast"]
        rate = "2M" if quick else "24M"
        args += ["-b:v", rate, "-maxrate", rate, "-bufsize", "4M" if quick else "48M",
                 "-frames:v", "24" if quick else "120", "-movflags", "+faststart", f"clip-{batch:02}.mp4"]
    elif kind in ("png", "jpeg"):
        args += (["-c:v", "png", "-pix_fmt", "rgb24", "-compression_level", "6"] if kind == "png"
                 else ["-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "2"])
        frames = 2 if quick else (4 if kind == "png" else 12)
        args += ["-frames:v", str(frames), "-f", "image2", f"frame-{batch:02}-%03d.{SUFFIX[kind]}"]
    elif kind == "rgb":
        args += ["-c:v", "rawvideo", "-pix_fmt", "rgb24", "-frames:v", "2" if quick else "8",
                 "-f", "rawvideo", "pattern.rgb"]
    else:
        raise ValueError("Unknown media case")
    return args


def asset_pack(path, seed, quick):
    """A deterministic DEFLATE archive of procedural, unencoded RGBA maps and a shader."""
    count, width = (3, 128) if quick else (24, 512)
    rng = random.Random(seed)
    with zipfile.ZipFile(path, "x") as archive:
        def add(name, content):
            info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)

        add("manifest.json", json.dumps({"format": "rgba8", "tiles": count, "edge": width}).encode())
        add("shaders/map.frag", b"uniform sampler2D terrain; in vec2 uv; out vec4 color;\n"
                                b"void main() { color = texture(terrain, uv); }\n")
        pixels = width * width
        for tile in range(count):
            # Two noisy channels, a horizontal ramp and a constant opaque alpha.
            image = bytearray(4 * pixels)
            image[0::4] = rng.randbytes(pixels)
            image[1::4] = rng.randbytes(pixels)
            image[2::4] = bytes((x + tile) % 256 for x in range(width)) * width
            image[3::4] = b"\xff" * pixels
            add(f"terrain/tile-{tile:03}.rgba", bytes(image))
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError("Generated ZIP failed CRC validation")


def generate(folder, ffmpeg, kind, quick, seed, encoder):
    folder.mkdir(mode=0o700)
    if kind == "deflated_assets":
        asset_pack(folder / "terrain.zip", seed, quick)
    else:
        env = encoder_environment()
        # Stop on a complete file boundary. Never pad or trim an encoded file.
        for batch in range(12):
            args = encode_command(ffmpeg, kind, quick, seed, batch, encoder)
            subprocess.run(args, cwd=folder, env=env, stdin=subprocess.DEVNULL, check=True)
            if quick or kind == "rgb" or sum(p.stat().st_size for p in folder.iterdir()) >= 12 * MIB:
                break
    paths = sorted(folder.iterdir())
    if not paths or any(not p.is_file() or p.is_symlink() or not p.stat().st_size for p in paths):
        raise ValueError(f"Missing or unexpected files in generated {kind} fixture")
    total = sum(p.stat().st_size for p in paths)
    if not quick and not 10 * MIB <= total <= 50 * MIB:
        raise ValueError(f"Unexpected {kind} fixture size of {total} bytes")
    if kind == "rgb":
        width, height = dimensions(kind, quick)
        if total != width * height * 3 * (2 if quick else 8):
            raise ValueError("Generated RGB frame count differs from request")
    return len(paths), total
