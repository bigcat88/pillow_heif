# ruff: noqa
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pefile

HERE = Path(__file__).parent
IMAGES = HERE.parents[1] / "tests" / "images"
DECODES = {
    "8bit, one tile": ("one_tile_8bit.heic", 1),
    "10bit camera, 1 thread": ("cat.hif", 1),
    "10bit 420, one tile": ("one_tile_10bit_420.heic", 1),
    "10bit 422, one tile": ("one_tile_10bit_422.heic", 1),
    "iPhone tiles, 1 thread": ("pug.heic", 1),
    "iPhone tiles, 4 threads": ("pug.heic", 4),
}
ENCODES = {"8bit_default": 1, "10bit_default": 1, "8bit_ultrafast": 3}
ROUNDS = 4
REFERENCE = "pypi-1.9.0"


def worker(python, task, work, *args, timeout=600):
    cmd = [str(python), str(HERE / "worker.py"), task, str(work), *map(str, args)]
    ret = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if ret.returncode != 0:
        return {"failed": ret.returncode, "stderr": ret.stderr[-1500:]}
    return json.loads(ret.stdout.splitlines()[-1])


def wheel_dlls(wheel):
    rows = []
    with zipfile.ZipFile(wheel) as archive, tempfile.TemporaryDirectory() as tmp:
        for item in archive.infolist():
            if not item.filename.lower().endswith((".dll", ".pyd")):
                continue
            pe = pefile.PE(archive.extract(item, tmp), fast_load=True)
            pe.parse_data_directories(pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"])
            imports = sorted(entry.dll.decode() for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []))
            pe.close()
            rows.append({
                "name": Path(item.filename).name,
                "kb": item.file_size // 1024,
                "packed_kb": item.compress_size // 1024,
                "crt": (
                    "ucrt"
                    if any(i.startswith("api-ms-win-crt") for i in imports)
                    else "msvcrt" if "msvcrt.dll" in imports else "-"
                ),
                "imports": [i for i in imports if not i.startswith("api-ms-win-")],
            })
    return rows


def main():
    mode, venvs, wheels, out = sys.argv[1], *map(Path, sys.argv[2:5])
    pythons = {
        p.name: next(q for q in (p / "Scripts" / "python.exe", p / "bin" / "python") if q.exists())
        for p in sorted(venvs.iterdir())
    }
    work = Path(tempfile.mkdtemp())
    generated = worker(pythons[REFERENCE], "generate", work, IMAGES)
    if "failed" in generated:
        sys.exit(generated["stderr"])

    variants = {name: {"info": worker(python, "info", work)} for name, python in pythons.items()}
    if mode == "timings":
        measure(pythons, variants, work)
        report = timings_report(variants)
    else:
        check(pythons, variants, work, wheels)
        report = checks_report(variants)
    out.write_text(json.dumps({"cpu": platform.processor(), "variants": variants}, indent=1))
    print(report)


def measure(pythons, variants, work):
    order = list(pythons)
    for round_number in range(ROUNDS):
        for name in order[round_number % len(order) :] + order[: round_number % len(order)]:
            timings = variants[name].setdefault("timings", {})
            for title, (file, threads) in DECODES.items():
                ret = worker(pythons[name], "decode", work, file, 3, threads)
                timings.setdefault(f"decode {title}", []).append(ret)
            for case, repeat in ENCODES.items():
                timings.setdefault(f"encode {case}", []).append(worker(pythons[name], "encode", work, case, repeat))
            timings.setdefault("decode 24 images in 4 threads", []).append(worker(pythons[name], "parallel", work, 2))
        print(f"round {round_number + 1}/{ROUNDS}", file=sys.stderr, flush=True)


def check(pythons, variants, work, wheels):
    for name, python in pythons.items():
        entry = variants[name]
        wheel = next((wheels / name).glob("*cp313-cp313-*.whl"), None)
        if wheel and sys.platform == "win32":
            entry["wheel_kb"] = wheel.stat().st_size // 1024
            entry["dlls"] = wheel_dlls(wheel)
        entry["corpus"] = worker(python, "corpus", work, IMAGES)
        entry["sweep"] = worker(python, "sweep", work)
        entry["stress"] = worker(python, "stress", work, 40)
        entry["coexist"] = {first: worker(python, "coexist", work, first) for first in ("ours", "others")}


def table(variants, rows):
    lines = ["| | " + " | ".join(variants) + " |", "|---" * (len(variants) + 1) + "|"]
    lines += [f"| {title} | " + " | ".join(str(v) for v in values) + " |" for title, values in rows]
    return lines


def timings_report(variants):
    entries = [v["timings"] for v in variants.values()]
    base = variants[REFERENCE]["timings"]

    def best(runs):
        times = [r["min_ms"] for r in runs if "min_ms" in r]
        return statistics.median(times) if times else None

    rows = [("encoder", [next(iter(v["info"]["info"]["encoders"].values()), "-") for v in variants.values()])]
    for key in base:
        reference = best(base[key])
        values = [best(e[key]) for e in entries]
        cells = ["FAILED" if v is None else f"{v:.0f} ({(v / reference - 1) * 100:+.1f}%)" for v in values]
        rows.append((f"{key}, ms", cells))
    for key in base:
        rows.append((f"peak MB, {key}", [e[key][0].get("process", {}).get("peak_mb", "-") for e in entries]))
    for key in base:
        digests = [",".join(sorted({r.get("sha", "-")[:8] for r in e[key]})) for e in entries]
        if set(digests) != {"-"}:
            rows.append((f"output, {key}", digests))
    for case in ENCODES:
        rows.append((f"bytes, encode {case}", [e[f"encode {case}"][0].get("bytes", "-") for e in entries]))
    return "\n".join(table(variants, rows))


def checks_report(variants):
    entries = list(variants.values())
    files = variants[REFERENCE]["corpus"]["files"]
    rows = [
        ("wheel, KB", [v.get("wheel_kb", "-") for v in entries]),
        ("import, ms", [v["info"].get("import_ms") for v in entries]),
        (
            f"decoded differently, of {len(files)} files",
            [sum(v["corpus"].get("files", {}).get(k) != files[k] for k in files) for v in entries],
        ),
        ("stress iterations", [v["stress"].get("iterations", "CRASH") for v in entries]),
        ("stress errors", [v["stress"].get("error_count", "-") for v in entries]),
    ]
    for bits in ("8bit", "10bit"):
        base = variants[REFERENCE]["sweep"][bits]
        cells = []
        for v in entries:
            drops = [(b[1] - a[1], a[0]) for a, b in zip(v["sweep"].get(bits, []), base, strict=False)]
            cells.append("FAILED" if not drops else "{:.2f} dB at quality {}".format(*max(drops)))
        rows.append((f"largest PSNR loss, quality 50-100, {bits}", cells))
    for key in ("handles", "private_mb"):
        before = [v["stress"].get("before", {}).get(key, "-") for v in entries]
        after = [v["stress"].get("process", {}).get(key, "-") for v in entries]
        rows.append((f"stress {key}", [f"{b} → {a}" for b, a in zip(before, after, strict=True)]))
    for first in ("ours", "others"):
        results = [v["coexist"][first] for v in entries]
        rows.append((
            f"with numpy, scipy, cv2, av ({first} first)",
            [f"FAILED {r['failed']}" if "failed" in r else "ok" for r in results],
        ))
    lines = [*table(variants, rows), ""]
    for name, entry in variants.items():
        for dll in entry.get("dlls", []):
            lines.append(f"- {name}: `{dll['name']}` {dll['kb']} KB ({dll['packed_kb']} packed), {dll['crt']}")
        lines.append(f"- {name}: runtimes loaded with the others: {entry['coexist']['ours'].get('modules')}")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
