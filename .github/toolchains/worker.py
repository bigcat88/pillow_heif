# ruff: noqa
import ctypes
import hashlib
import io
import json
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def process_stats():
    if sys.platform != "win32":
        return {}

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t)
            for name in (
                "PeakWorkingSetSize",
                "WorkingSetSize",
                "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage",
                "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage",
                "PagefileUsage",
                "PeakPagefileUsage",
                "PrivateUsage",
            )
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    process = ctypes.c_void_p(kernel32.GetCurrentProcess())
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    handles = ctypes.c_ulong()
    if not kernel32.GetProcessHandleCount(process, ctypes.byref(handles)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {
        "peak_mb": round(counters.PeakPagefileUsage / 2**20, 1),
        "private_mb": round(counters.PrivateUsage / 2**20, 1),
        "handles": handles.value,
    }


def loaded_modules():
    if sys.platform != "win32":
        return []
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    process = ctypes.c_void_p(kernel32.GetCurrentProcess())
    modules = (ctypes.c_void_p * 2048)()
    needed = ctypes.c_ulong()
    if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    names = []
    for module in modules[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
        name = ctypes.create_unicode_buffer(1024)
        psapi.GetModuleBaseNameW(process, ctypes.c_void_p(module), name, 1024)
        names.append(name.value)
    return names


def timed(func, repeat):
    func()
    times = []
    for _ in range(repeat):
        start = time.perf_counter()
        func()
        times.append(time.perf_counter() - start)
    return {"min_ms": round(min(times) * 1000, 2), "median_ms": round(statistics.median(times) * 1000, 2)}


def generate(work, images):
    import numpy as np
    from PIL import Image

    import pillow_heif

    pillow_heif.register_heif_opener()
    photo = pillow_heif.open_heif(images / "heif_other" / "pug.heic").to_pillow().convert("RGB")
    photo.save(work / "one_tile_8bit.heic", quality=60)
    small = photo.resize((2016, 1512), Image.Resampling.LANCZOS)
    np.save(work / "small_8.npy", np.asarray(small))
    small.save(work / "small.heic", quality=60)

    photo = pillow_heif.open_heif(images / "heif_other" / "cat.hif", convert_hdr_to_8bit=False)[0]
    assert photo.mode == "RGB;16"
    pixels = np.asarray(photo)
    np.save(work / "small_16.npy", np.ascontiguousarray(pixels[600:2112, 1000:3016]))
    for chroma in (420, 422):
        pillow_heif.from_bytes("RGB;16", photo.size, np.ascontiguousarray(pixels).tobytes()).save(
            work / f"one_tile_10bit_{chroma}.heic", quality=60, chroma=chroma
        )
    for name in ("pug.heic", "cat.hif"):
        (work / name).write_bytes((images / "heif_other" / name).read_bytes())


def decode(path, repeat, threads=None):
    import pillow_heif

    if threads:
        pillow_heif.options.DECODE_THREADS = threads
    blob = Path(path).read_bytes()

    def load():
        image = pillow_heif.open_heif(io.BytesIO(blob), convert_hdr_to_8bit=False)[0]
        image.load()
        return image

    result = timed(load, repeat)
    result["sha"] = hashlib.sha256(bytes(load().data)).hexdigest()[:16]
    return result


def encode(work, case, repeat):
    import numpy as np

    import pillow_heif

    source, mode, params = {
        "8bit_default": ("small_8.npy", "RGB", {}),
        "10bit_default": ("small_16.npy", "RGB;16", {}),
        "8bit_ultrafast": ("small_8.npy", "RGB", {"enc_params": {"preset": "ultrafast"}}),
    }[case]
    pixels = np.load(work / source).tobytes()
    out = None

    def run():
        nonlocal out
        out = io.BytesIO()
        pillow_heif.from_bytes(mode, (2016, 1512), pixels).save(out, quality=60, **params)

    result = timed(run, repeat)
    result["sha"] = hashlib.sha256(out.getvalue()).hexdigest()[:16]
    result["bytes"] = len(out.getvalue())
    return result


def parallel_decode(work, repeat):
    import pillow_heif

    pillow_heif.options.DECODE_THREADS = 1
    blob = (work / "small.heic").read_bytes()

    def one(_):
        pillow_heif.open_heif(io.BytesIO(blob))[0].load()

    with ThreadPoolExecutor(4) as pool:
        return timed(lambda: list(pool.map(one, range(24))), repeat)


def corpus(images):
    import pillow_heif

    digests = {}
    for path in sorted(p for p in images.rglob("*") if p.suffix.lower() in {".heic", ".heif", ".hif"}):
        if path.name == "200MP.heic":
            continue
        try:
            heif_file = pillow_heif.open_heif(path, convert_hdr_to_8bit=False)
            sha = hashlib.sha256()
            for image in heif_file:
                sha.update(f"{image.mode}{image.size}".encode())
                sha.update(bytes(image.data))
            digests[path.relative_to(images).as_posix()] = sha.hexdigest()[:16]
        except Exception as e:
            digests[path.relative_to(images).as_posix()] = type(e).__name__
    return {"files": digests}


def sweep(work):
    import numpy as np

    import pillow_heif

    result = {}
    for bits, mode, source in ((8, "RGB", "small_8.npy"), (10, "RGB;16", "small_16.npy")):
        pixels = np.ascontiguousarray(np.load(work / source)[400:1040, 600:1240])
        scale = 1 if bits == 8 else 256
        values = []
        for quality in range(50, 101):
            out = io.BytesIO()
            pillow_heif.from_bytes(mode, (640, 640), pixels.tobytes()).save(out, quality=quality, chroma=444)
            decoded = np.asarray(pillow_heif.open_heif(out, convert_hdr_to_8bit=False)[0])
            error = np.abs(decoded.astype(np.float64) - pixels) / scale
            values.append([quality, round(10 * np.log10(255**2 / (error**2).mean()), 2), round(error.max(), 1)])
        result[f"{bits}bit"] = values
    return result


def stress(work, seconds):
    import numpy as np

    import pillow_heif

    pixels = np.load(work / "small_8.npy")[:256, :256].tobytes()
    reference = None
    errors = []
    lock = threading.Lock()

    def one(_):
        nonlocal reference
        try:
            out = io.BytesIO()
            pillow_heif.from_bytes("RGB", (256, 256), pixels).save(out, quality=60, enc_params={"preset": "ultrafast"})
            image = pillow_heif.open_heif(out)[0]
            sha = hashlib.sha256(bytes(image.data)).hexdigest()
            with lock:
                reference = reference or sha
                if sha != reference:
                    errors.append("different pixels")
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")

    def batch(count):
        # a new pool per batch, so that threads that used the libraries also exit
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(count)))

    batch(200)
    before = process_stats()
    done = 0
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        batch(100)
        done += 100
    return {"iterations": done, "errors": errors[:5], "error_count": len(errors), "before": before}


def coexist(work, first):
    result = {}

    def others():
        import av
        import cv2
        import numpy as np
        import scipy.linalg

        matrix = np.random.default_rng(0).normal(size=(300, 300))
        scipy.linalg.svd(matrix)
        scipy.linalg.lu(matrix)
        image = np.load(work / "small_8.npy")
        assert cv2.imencode(".png", image)[0]
        cv2.GaussianBlur(image, (9, 9), 0)
        out = io.BytesIO()
        with av.open(out, "w", format="mp4") as container:
            stream = container.add_stream("libx265", rate=24)
            stream.width, stream.height, stream.pix_fmt = 640, 480, "yuv420p"
            for _ in range(5):
                frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(image[:480, :640]), format="rgb24")
                container.mux(stream.encode(frame))
            container.mux(stream.encode())
        out.seek(0)
        with av.open(out) as container:
            result["av_frames"] = sum(1 for _ in container.decode(video=0))

    def ours():
        result["encode"] = encode(work, "8bit_ultrafast", 1)["sha"]
        result["decode"] = decode(work / "cat.hif", 1)["sha"]

    for step in (ours, others, ours, others) if first == "ours" else (others, ours, others, ours):
        step()
    names = (
        "stdc++",
        "libc++",
        "gcc_s",
        "winpthread",
        "msvcp",
        "vcruntime",
        "msvcrt",
        "ucrtbase",
        "x265",
        "heif",
        "de265",
    )
    result["modules"] = sorted(m for m in loaded_modules() if any(n in m.lower() for n in names))
    return result


def info():
    start = time.perf_counter()
    import pillow_heif

    elapsed = time.perf_counter() - start
    return {"import_ms": round(elapsed * 1000, 1), "info": pillow_heif.libheif_info(), "python": sys.version}


def main():
    task, work, *args = sys.argv[1:]
    work = Path(work)
    if task == "generate":
        generate(work, Path(args[0]))
        result = {}
    elif task == "decode":
        result = decode(work / args[0], int(args[1]), int(args[2]))
    elif task == "encode":
        result = encode(work, args[0], int(args[1]))
    elif task == "parallel":
        result = parallel_decode(work, int(args[0]))
    elif task == "corpus":
        result = corpus(Path(args[0]))
    elif task == "sweep":
        result = sweep(work)
    elif task == "stress":
        result = stress(work, float(args[0]))
    elif task == "coexist":
        result = coexist(work, args[0])
    else:
        result = info()
    result["process"] = process_stats()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
