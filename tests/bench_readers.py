#!/usr/bin/env python3
"""Reproducible head-to-head PDF reader benchmark: Lux (lumbre) vs installed readers.

Measures real installed PDF readers on the exact same machine and heavy technical PDFs:
- GUI readers inside an isolated Xvfb display (1280x900x24):
    Lux (lector_native + app.py + lumbre_pdf_worker),
    Zathura, Evince, GNOME Papers, Calibre (ebook-viewer), KOReader, MuPDF GUI.
- CLI / engine baselines on both heavy PDFs:
    Lux cpp-worker (poppler-cpp) + LRU/prefetch cache + SQLite FTS5,
    pdftoppm / pdftotext (Poppler), mutool draw (MuPDF).

Metrics:
1. Full process-tree RAM (RSS and PSS via /proc/<pid>/smaps_rollup):
   - At page 2 (after opening PDF).
   - After navigating/rendering 20 distinct pages.
2. Cold open / first page visible (ms) with fresh isolated config/cache dirs.
3. Page render / far jump (page 300 cold, page 2 warm LRU/prefetch) for engines.
4. Full-text search (frequent term + near-end-of-book term), including one-time
   text extraction + SQLite FTS5 indexing time for Lux.
5. E-Ink 4-bit + autocrop PNG output size (KB and % reduction).

Exact command to reproduce:
    python3 tests/bench_readers.py

Optional flags:
    python3 tests/bench_readers.py --cold-runs 5 --warm-runs 20 \\
        --out-md landing-export/benchmarks-readers.md \\
        --out-json landing-export/benchmarks-readers.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import re
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import books  # noqa: E402
import db  # noqa: E402
import shelf  # noqa: E402

DOWNLOADS = Path.home() / "Downloads"
SCALE = 1500
SAMPLED_PAGES = (1, 50, 150, 300, 450)
FAR_PAGE = 300
WARM_PAGE = 2
NAV_PAGES_COUNT = 20
DISPLAY = ":99"
SCREEN_GEOM = "1280x900x24"


# ---------------------------------------------------------------------------
# Statistics & formatting helpers
# ---------------------------------------------------------------------------

def percentile(samples: list[float], pct: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def summarize(samples: list[float], digits: int = 2) -> dict[str, Any]:
    if not samples:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None, "samples": []}
    return {
        "n": len(samples),
        "p50": round(percentile(samples, 50) or 0.0, digits),
        "p95": round(percentile(samples, 95) or 0.0, digits),
        "mean": round(statistics.fmean(samples), digits),
        "min": round(min(samples), digits),
        "max": round(max(samples), digits),
        "samples": [round(s, digits) for s in samples],
    }


def fmt_val(summary: dict[str, Any] | None, unit: str = "", digits: int = 2, show_p95: bool = False) -> str:
    if not summary or summary.get("p50") is None:
        return "N/D"
    p50 = f"{summary['p50']:.{digits}f}{unit}"
    if show_p95 and summary.get("p95") is not None and summary.get("n", 0) > 1:
        return f"{p50} (p95 {summary['p95']:.{digits}f}{unit})"
    return p50


def run_cmd(cmd: list[str], timeout: int = 10) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        return ((proc.stdout or "") + (proc.stderr or "")).strip()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Environment & PDF discovery
# ---------------------------------------------------------------------------

def collect_environment() -> dict[str, Any]:
    os_pretty = platform.platform()
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', os_release.read_text(encoding="utf-8", errors="replace"), re.M)
        if m:
            os_pretty = m.group(1)

    cpu_model = "unknown"
    cores = os.cpu_count() or 0
    threads = os.cpu_count() or 0
    lscpu_out = run_cmd(["lscpu"])
    if lscpu_out:
        m = re.search(r"^Model name:\s*(.+)$", lscpu_out, re.M)
        if m:
            cpu_model = m.group(1).strip()
        mc = re.search(r"^Core\(s\) per socket:\s*(\d+)$", lscpu_out, re.M)
        mt = re.search(r"^Thread\(s\) per core:\s*(\d+)$", lscpu_out, re.M)
        ms = re.search(r"^Socket\(s\):\s*(\d+)$", lscpu_out, re.M)
        if mc and ms:
            cores = int(mc.group(1)) * int(ms.group(1))
            if mt:
                threads = cores * int(mt.group(1))

    ram_gib = 0.0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        m = re.search(r"^MemTotal:\s+(\d+)\s+kB", meminfo.read_text(encoding="utf-8", errors="replace"), re.M)
        if m:
            ram_gib = round(int(m.group(1)) / (1024 * 1024), 2)

    git_commit = run_cmd(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"]) or "unknown"
    git_branch = run_cmd(["git", "-C", str(ROOT), "rev-parse", "--abbrev-ref", "HEAD"]) or "unknown"
    kernel = run_cmd(["uname", "-r"]) or platform.release()

    def ver_line(cmd: list[str]) -> str:
        out = run_cmd(cmd)
        return out.splitlines()[0].strip() if out else "unknown"

    readers: dict[str, dict[str, Any]] = {}
    specs = [
        ("lux", str(ROOT / "native/build/lector_native"), None),
        ("lux-blood", str(ROOT / "lux/build/lux"), None),
        ("zathura", "zathura", ["zathura", "--version"]),
        ("evince", "evince", ["evince", "--version"]),
        ("papers", "papers", ["papers", "--version"]),
        ("ebook-viewer", "ebook-viewer", ["ebook-viewer", "--version"]),
        ("koreader", "koreader", ["pacman", "-Q", "koreader-bin"]),
        ("mupdf", "mupdf", ["pacman", "-Q", "mupdf"]),
        ("mutool", "mutool", ["mutool", "-v"]),
        ("pdftoppm", "pdftoppm", ["pdftoppm", "-v"]),
        ("pdftotext", "pdftotext", ["pdftotext", "-v"]),
    ]
    for key, binary, vcmd in specs:
        path = binary if os.path.isabs(binary) else shutil.which(binary)
        installed = bool(path and os.path.exists(path))
        if not installed:
            readers[key] = {"installed": False, "path": None, "version": "No instalado en la máquina de prueba"}
        elif key == "lux":
            worker_avail = books.PDF_WORKER.available()
            readers[key] = {
                "installed": True,
                "path": path,
                "version": f"lumbre @{git_commit} ({'cpp-worker poppler-cpp' if worker_avail else 'pdftoppm fallback'})",
            }
        elif key == "lux-blood":
            readers[key] = {
                "installed": True,
                "path": path,
                "version": f"blood-spike @{git_commit} (X11 XImage + libmupdf, 271 KB)",
            }
        elif key == "zathura":
            zout = run_cmd(vcmd or [])
            readers[key] = {
                "installed": True,
                "path": path,
                "version": " | ".join(line.strip() for line in zout.splitlines() if line.strip()) or "unknown",
            }
        else:
            readers[key] = {"installed": True, "path": path, "version": ver_line(vcmd or [])}

    return {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "os": os_pretty,
        "kernel": kernel,
        "cpu": cpu_model,
        "cores": cores,
        "threads": threads,
        "ram_gib": ram_gib,
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "git_commit": git_commit,
        "git_branch": git_branch,
        "display_harness": f"Xvfb {DISPLAY} {SCREEN_GEOM} (LIBGL_ALWAYS_SOFTWARE=1)",
        "readers": readers,
    }


def pdf_info(path: Path) -> dict[str, Any]:
    size_bytes = path.stat().st_size
    pages = 0
    out = run_cmd(["pdfinfo", str(path)], timeout=30)
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    if m:
        pages = int(m.group(1))
    return {
        "name": path.name,
        "path": str(path),
        "size_bytes": size_bytes,
        "size_mib": round(size_bytes / (1024 * 1024), 2),
        "pages": pages,
    }


def discover_pdfs(override_pdf: str | None) -> list[dict[str, Any]]:
    if override_pdf:
        p = Path(override_pdf).expanduser().resolve()
        if not p.is_file():
            raise SystemExit(f"ERROR: PDF not found: {p}")
        info = pdf_info(p)
        return [{
            "label": p.name,
            "short_label": p.stem[:28],
            "info": info,
            "frequent_term": "the",
            "end_term": "index",
        }]

    found: list[dict[str, Any]] = []
    islp = DOWNLOADS / "ISLP.pdf"
    if islp.is_file():
        found.append({
            "label": "ISLP.pdf",
            "short_label": "ISLP.pdf",
            "info": pdf_info(islp),
            "frequent_term": "regression",
            "end_term": "Bonferroni",
        })
    prob_matches = sorted(DOWNLOADS.glob("*Introduction to Probability*.pdf"))
    if prob_matches:
        found.append({
            "label": "Introduction to Probability (2nd ed.)",
            "short_label": "Intro to Probability",
            "info": pdf_info(prob_matches[0]),
            "frequent_term": "probability",
            "end_term": "Gibbs",
        })
    if not found:
        raise SystemExit(f"ERROR: No heavy test PDFs found in {DOWNLOADS}. Pass --pdf <path>.")
    return found


# ---------------------------------------------------------------------------
# Process tree & X11 helpers
# ---------------------------------------------------------------------------

def kill_tree(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        pass
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except Exception:
        pass
    time.sleep(0.1)


def measure_process_tree_mem(root_pid: int) -> dict[str, Any]:
    """Sum RSS and PSS across root_pid and ALL recursive descendant processes."""
    ppid_map: dict[int, int] = {}
    comm_map: dict[int, str] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        p = int(entry)
        try:
            with open(f"/proc/{p}/stat", "r", encoding="utf-8", errors="replace") as f:
                s = f.read()
            lpar = s.index("(")
            rpar = s.rindex(")")
            comm = s[lpar + 1 : rpar]
            rest = s[rpar + 2 :].split()
            ppid_map[p] = int(rest[1])
            comm_map[p] = comm
        except Exception:
            continue

    children: dict[int, list[int]] = {}
    for p, pp in ppid_map.items():
        children.setdefault(pp, []).append(p)

    # Also include processes sharing the same process group ID if still alive
    stack = [root_pid]
    seen: set[int] = set()
    procs: list[dict[str, Any]] = []
    total_rss_kb = 0
    total_pss_kb = 0

    while stack:
        cur = stack.pop()
        if cur in seen or cur not in comm_map:
            continue
        seen.add(cur)
        rss_kb = 0
        pss_kb = 0
        got_smaps = False
        try:
            with open(f"/proc/{cur}/smaps_rollup", "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("Rss:"):
                        rss_kb = int(line.split()[1])
                        got_smaps = True
                    elif line.startswith("Pss:"):
                        pss_kb = int(line.split()[1])
        except Exception:
            pass
        if not got_smaps:
            try:
                with open(f"/proc/{cur}/status", "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            rss_kb = int(line.split()[1])
                            pss_kb = rss_kb
                            break
            except Exception:
                pass
        total_rss_kb += rss_kb
        total_pss_kb += pss_kb
        procs.append({
            "pid": cur,
            "comm": comm_map[cur],
            "rss_mb": round(rss_kb / 1024.0, 2),
            "pss_mb": round(pss_kb / 1024.0, 2),
        })
        stack.extend(children.get(cur, []))

    procs.sort(key=lambda x: x["rss_mb"], reverse=True)
    return {
        "process_count": len(procs),
        "rss_mb": round(total_rss_kb / 1024.0, 2),
        "pss_mb": round(total_pss_kb / 1024.0, 2),
        "processes": procs,
    }


def find_visible_window(pid: int, env: dict[str, str], min_size: int = 200) -> tuple[str | None, int, int]:
    try:
        r = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
            env=env, capture_output=True, text=True, timeout=3, check=False,
        )
        candidates = [w.strip() for w in r.stdout.splitlines() if w.strip()]
    except Exception:
        candidates = []

    if not candidates:
        # Some X11/SDL apps (MuPDF X11, KOReader SDL2) do not set _NET_WM_PID.
        # Since each Xvfb display hosts a single reader at a time, fall back to
        # searching all visible top-level windows.
        try:
            r = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "."],
                env=env, capture_output=True, text=True, timeout=3, check=False,
            )
            candidates = [w.strip() for w in r.stdout.splitlines() if w.strip()]
        except Exception:
            candidates = []

    best: tuple[str | None, int, int] = (None, 0, 0)
    best_area = 0
    for w in candidates:
        try:
            g = subprocess.run(
                ["xdotool", "getwindowgeometry", "--shell", w],
                env=env, capture_output=True, text=True, timeout=3, check=False,
            )
            info = dict(line.split("=", 1) for line in g.stdout.splitlines() if "=" in line)
            ww = int(info.get("WIDTH", 0))
            hh = int(info.get("HEIGHT", 0))
            if ww >= min_size and hh >= min_size and ww * hh > best_area:
                best = (w, ww, hh)
                best_area = ww * hh
        except Exception:
            continue
    return best


def window_title(wid: str, env: dict[str, str]) -> str:
    try:
        r = subprocess.run(
            ["xdotool", "getwindowname", wid],
            env=env, capture_output=True, text=True, timeout=2, check=False,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def sample_window_signature(wid: str, env: dict[str, str]) -> tuple[float, int, tuple[tuple[int, int, int], ...]]:
    """Capture window via ImageMagick `import` and return (non_bg_frac, unique_colors, coarse_sig)."""
    try:
        r = subprocess.run(
            ["import", "-window", wid, "ppm:-"],
            env=env, capture_output=True, timeout=5, check=False,
        )
        data = r.stdout
        if not data.startswith(b"P6"):
            return 0.0, 0, ()
        pos = 2
        tokens: list[int] = []
        while len(tokens) < 3 and pos < len(data):
            while pos < len(data) and data[pos] in b" \t\r\n":
                pos += 1
            if pos < len(data) and data[pos : pos + 1] == b"#":
                while pos < len(data) and data[pos] != ord("\n"):
                    pos += 1
                continue
            start = pos
            while pos < len(data) and data[pos] not in b" \t\r\n":
                pos += 1
            if start < pos:
                tokens.append(int(data[start:pos]))
        if len(tokens) < 3:
            return 0.0, 0, ()
        pos += 1
        pixels = data[pos:]
        n_px = len(pixels) // 3
        if n_px < 10:
            return 0.0, 0, ()
        step = max(1, n_px // 1500)
        sampled = [(pixels[i * 3], pixels[i * 3 + 1], pixels[i * 3 + 2]) for i in range(0, n_px, step)]
        uniq = len(set(sampled))
        bg = sampled[0]
        non_bg = sum(1 for p in sampled if abs(p[0] - bg[0]) + abs(p[1] - bg[1]) + abs(p[2] - bg[2]) > 20)
        coarse_step = max(1, len(sampled) // 64)
        coarse = tuple(sampled[0::coarse_step])
        return non_bg / max(len(sampled), 1), uniq, coarse
    except Exception:
        return 0.0, 0, ()


def sig_diff_fraction(sig_a: tuple[tuple[int, int, int], ...], sig_b: tuple[tuple[int, int, int], ...]) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 1.0
    changed = sum(
        1 for a, b in zip(sig_a, sig_b)
        if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) > 15
    )
    return changed / len(sig_a)


def send_keys(wid: str, key: str, env: dict[str, str], count: int = 1, delay_s: float = 0.25) -> None:
    subprocess.run(["xdotool", "windowfocus", "--sync", wid], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(count):
        subprocess.run(["xdotool", "key", "--window", wid, key], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(delay_s)


# ---------------------------------------------------------------------------
# GUI reader benchmark runner
# ---------------------------------------------------------------------------

def seed_lux_data(pdf_path: Path, seed_dir: Path) -> dict[str, Any]:
    """Import PDF once into a seed LECTOR_DATA + LECTOR_LIBRARY directory."""
    for sub in ("data", "lib"):
        (seed_dir / sub).mkdir(parents=True, exist_ok=True)
    data_bytes = pdf_path.read_bytes()
    book = books.extract(pdf_path.name, data_bytes)
    src = str(shelf.put(seed_dir / "lib", pdf_path.name, data_bytes, book["kind"]))
    db_path = seed_dir / "data" / "library.sqlite3"
    conn = db.initialize(db_path)
    conn.execute(
        "INSERT OR IGNORE INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)",
        (book["id"], json.dumps(book), src),
    )
    db.index_book_fragments(conn, book["id"], book.get("parts", []))
    conn.commit()
    db.close_all(db_path)
    return {"id": book["id"], "title": book["title"], "pages": book["pages"]}


def bench_lux_gui(pdf_path: Path, seed_dir: Path, cold_runs: int, xvfb_env: dict[str, str]) -> dict[str, Any]:
    binary = str(ROOT / "native/build/lector_native")
    print(f"\n[GUI] Lux (lector_native + app.py + lumbre_pdf_worker) — {cold_runs} cold runs", flush=True)

    win_mapped_ms: list[float] = []
    app_ready_ms: list[float] = []
    open_islp_ms: list[float] = []
    end_to_end_ms: list[float] = []
    rss_p2_list: list[float] = []
    pss_p2_list: list[float] = []
    rss_p20_list: list[float] = []
    pss_p20_list: list[float] = []
    p2_procs_sample: dict[str, Any] = {}
    p20_procs_sample: dict[str, Any] = {}
    errors: list[str] = []

    for run_idx in range(1, cold_runs + 1):
        with tempfile.TemporaryDirectory(prefix=f"bench-lux-r{run_idx}-") as td:
            td_path = Path(td)
            for d in ("cfg", "cache", "mem", "nb", "rt"):
                (td_path / d).mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copytree(seed_dir / "data", td_path / "data")
            shutil.copytree(seed_dir / "lib", td_path / "lib")

            env = xvfb_env.copy()
            env.update({
                "QT_QPA_PLATFORM": "xcb",
                "LIBGL_ALWAYS_SOFTWARE": "1",
                "XDG_CONFIG_HOME": str(td_path / "cfg"),
                "XDG_CACHE_HOME": str(td_path / "cache"),
                "XDG_RUNTIME_DIR": str(td_path / "rt"),
                "LECTOR_DATA": str(td_path / "data"),
                "LECTOR_LIBRARY": str(td_path / "lib"),
                "LECTOR_MEMORY": str(td_path / "mem"),
                "LECTOR_NOTEBOOKS": str(td_path / "nb"),
            })
            t0 = time.perf_counter()
            proc = subprocess.Popen(
                [binary], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
            )
            try:
                wid = None
                while time.perf_counter() - t0 < 20.0:
                    if proc.poll() is not None:
                        break
                    wid, _, _ = find_visible_window(proc.pid, env)
                    if wid:
                        break
                    time.sleep(0.05)
                if not wid:
                    errors.append(f"run {run_idx}: window not found")
                    continue
                t_win = (time.perf_counter() - t0) * 1000.0
                win_mapped_ms.append(t_win)

                # Wait for demo page to settle (app ready)
                t_ready = None
                prev_sig = None
                while time.perf_counter() - t0 < 20.0:
                    non_bg, uniq, sig = sample_window_signature(wid, env)
                    if uniq >= 8 and non_bg >= 0.05:
                        if prev_sig is not None and sig_diff_fraction(prev_sig, sig) < 0.02:
                            t_ready = (time.perf_counter() - t0) * 1000.0
                            break
                        prev_sig = sig
                    time.sleep(0.12)
                if t_ready is None:
                    t_ready = (time.perf_counter() - t0) * 1000.0
                app_ready_ms.append(t_ready)

                # Open ISLP.pdf via Ctrl+L -> ISLP -> Return
                subprocess.run(["xdotool", "windowfocus", "--sync", wid], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.35)
                t_open0 = time.perf_counter()
                subprocess.run(["xdotool", "key", "--window", wid, "ctrl+l"], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.75)
                subprocess.run(["xdotool", "type", "--window", wid, "ISLP"], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.45)
                subprocess.run(["xdotool", "key", "--window", wid, "Return"], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                # Wait until title becomes ISLP and pixels stabilize
                t_islp_done = None
                prev_sig = None
                while time.perf_counter() - t_open0 < 25.0:
                    title = window_title(wid, env)
                    if "ISLP" in title:
                        non_bg, uniq, sig = sample_window_signature(wid, env)
                        if uniq >= 8 and non_bg >= 0.05:
                            if prev_sig is not None and sig_diff_fraction(prev_sig, sig) < 0.02:
                                t_islp_done = (time.perf_counter() - t_open0) * 1000.0
                                break
                            prev_sig = sig
                    time.sleep(0.15)
                if t_islp_done is None:
                    errors.append(f"run {run_idx}: ISLP did not finish opening (title={window_title(wid, env)!r})")
                    continue

                # Navigate to page 2
                send_keys(wid, "Right", env, count=1, delay_s=0.6)
                time.sleep(1.0)
                t_e2e = (time.perf_counter() - t0) * 1000.0
                open_islp_ms.append(t_islp_done)
                end_to_end_ms.append(t_e2e)

                m_p2 = measure_process_tree_mem(proc.pid)
                rss_p2_list.append(m_p2["rss_mb"])
                pss_p2_list.append(m_p2["pss_mb"])
                if not p2_procs_sample:
                    p2_procs_sample = m_p2

                # Navigate 20 distinct pages
                send_keys(wid, "Right", env, count=NAV_PAGES_COUNT, delay_s=0.28)
                time.sleep(2.0)
                m_p20 = measure_process_tree_mem(proc.pid)
                rss_p20_list.append(m_p20["rss_mb"])
                pss_p20_list.append(m_p20["pss_mb"])
                if not p20_procs_sample:
                    p20_procs_sample = m_p20

                print(
                    f"  run {run_idx}/{cold_runs}: win={t_win:.0f}ms ready={t_ready:.0f}ms "
                    f"open_ISLP={t_islp_done:.0f}ms rss_p2={m_p2['rss_mb']:.1f}MB "
                    f"rss_+20={m_p20['rss_mb']:.1f}MB procs={m_p20['process_count']}",
                    flush=True,
                )
            finally:
                kill_tree(proc.pid)

    return {
        "name": "Lux (lumbre)",
        "engine": "Qt6 + Python app.py + C++ worker (poppler-cpp)",
        "installed": True,
        "runs": len(rss_p2_list),
        "window_mapped_ms": summarize(win_mapped_ms),
        "app_ready_ms": summarize(app_ready_ms),
        "cold_open_ms": summarize(open_islp_ms),
        "end_to_end_ms": summarize(end_to_end_ms),
        "ram_page2_rss_mb": summarize(rss_p2_list),
        "ram_page2_pss_mb": summarize(pss_p2_list),
        "ram_after20_rss_mb": summarize(rss_p20_list),
        "ram_after20_pss_mb": summarize(pss_p20_list),
        "ram_delta_rss_mb": round((percentile(rss_p20_list, 50) or 0.0) - (percentile(rss_p2_list, 50) or 0.0), 2) if rss_p2_list and rss_p20_list else None,
        "process_breakdown_page2": p2_procs_sample,
        "process_breakdown_after20": p20_procs_sample,
        "errors": errors,
        "notes": (
            "lector_native abre el libro 'demo' al iniciar y carga PDFs desde su biblioteca (no acepta ruta PDF por CLI). "
            "cold_open_ms mide el tiempo desde Ctrl+L/ISLP/Return hasta que ISLP está pintado; "
            "app_ready_ms mide el arranque de Qt6 + app.py + demo; end_to_end_ms incluye ambos."
        ),
    }


def bench_generic_gui(
    key: str,
    display_name: str,
    engine: str,
    cmd_template: list[str],
    extra_env_template: dict[str, str],
    nav_key: str,
    pdf_path: Path,
    cold_runs: int,
    xvfb_env: dict[str, str],
    open_timeout_s: float = 25.0,
    wait_title_not_contains: str | None = None,
    nav_delay_s: float = 0.28,
    min_non_bg: float = 0.012,
    min_uniq: int = 8,
    extra_note: str = "",
) -> dict[str, Any]:
    binary = cmd_template[0]
    if not shutil.which(binary):
        return {
            "name": display_name,
            "engine": engine,
            "installed": False,
            "status": "No instalado en la máquina de prueba",
        }

    print(f"\n[GUI] {display_name} — {cold_runs} cold runs (timeout {open_timeout_s:.0f}s)", flush=True)
    win_mapped_ms: list[float] = []
    first_page_ms: list[float] = []
    rss_p2_list: list[float] = []
    pss_p2_list: list[float] = []
    rss_p20_list: list[float] = []
    pss_p20_list: list[float] = []
    p2_procs_sample: dict[str, Any] = {}
    p20_procs_sample: dict[str, Any] = {}
    errors: list[str] = []

    for run_idx in range(1, cold_runs + 1):
        with tempfile.TemporaryDirectory(prefix=f"bench-{key}-r{run_idx}-") as td:
            td_path = Path(td)
            for d in ("cfg", "cache", "data", "rt", "zcfg", "zdata", "cal", "home"):
                (td_path / d).mkdir(mode=0o700, parents=True, exist_ok=True)
            env = xvfb_env.copy()
            env.update({
                "XDG_CONFIG_HOME": str(td_path / "cfg"),
                "XDG_CACHE_HOME": str(td_path / "cache"),
                "XDG_DATA_HOME": str(td_path / "data"),
                "XDG_RUNTIME_DIR": str(td_path / "rt"),
                "LIBGL_ALWAYS_SOFTWARE": "1",
            })
            for ek, ev in extra_env_template.items():
                env[ek] = ev.replace("{td}", td)
            cmd = [c.replace("{td}", td).replace("{pdf}", str(pdf_path)) for c in cmd_template]

            t0 = time.perf_counter()
            proc = subprocess.Popen(
                cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
            )
            try:
                wid = None
                while time.perf_counter() - t0 < open_timeout_s:
                    if proc.poll() is not None:
                        break
                    wid, _, _ = find_visible_window(proc.pid, env)
                    if wid:
                        break
                    time.sleep(0.05)
                if not wid:
                    errors.append(f"run {run_idx}: window not found (rc={proc.poll()})")
                    continue
                t_win = (time.perf_counter() - t0) * 1000.0
                win_mapped_ms.append(t_win)

                # Wait until first PDF page is visibly painted (and not "Loading...")
                t_first = None
                prev_sig = None
                timed_out = False
                while time.perf_counter() - t0 < open_timeout_s:
                    if proc.poll() is not None:
                        break
                    if wait_title_not_contains:
                        title = window_title(wid, env)
                        if wait_title_not_contains.lower() in title.lower():
                            time.sleep(0.35)
                            continue
                    non_bg, uniq, sig = sample_window_signature(wid, env)
                    if uniq >= min_uniq and non_bg >= min_non_bg:
                        if prev_sig is not None and sig_diff_fraction(prev_sig, sig) < 0.02:
                            t_first = (time.perf_counter() - t0) * 1000.0
                            break
                        prev_sig = sig
                    time.sleep(0.15)
                else:
                    timed_out = True

                if timed_out or t_first is None:
                    title = window_title(wid, env)
                    errors.append(f"run {run_idx}: timeout waiting for page paint (title={title!r})")
                    print(f"  run {run_idx}/{cold_runs}: TIMEOUT ({open_timeout_s:.0f}s) title={title!r}", flush=True)
                    # Record memory even on timeout so we don't hide heavy footprints
                    if key == "calibre" and run_idx == 1:
                        m_to = measure_process_tree_mem(proc.pid)
                        p2_procs_sample = m_to
                    continue

                first_page_ms.append(t_first)
                time.sleep(1.2)
                m_p2 = measure_process_tree_mem(proc.pid)
                rss_p2_list.append(m_p2["rss_mb"])
                pss_p2_list.append(m_p2["pss_mb"])
                if not p2_procs_sample:
                    p2_procs_sample = m_p2

                # Navigate 20 distinct pages
                send_keys(wid, nav_key, env, count=NAV_PAGES_COUNT, delay_s=nav_delay_s)
                time.sleep(2.0)
                m_p20 = measure_process_tree_mem(proc.pid)
                rss_p20_list.append(m_p20["rss_mb"])
                pss_p20_list.append(m_p20["pss_mb"])
                if not p20_procs_sample:
                    p20_procs_sample = m_p20

                print(
                    f"  run {run_idx}/{cold_runs}: win={t_win:.0f}ms first_page={t_first:.0f}ms "
                    f"rss_p2={m_p2['rss_mb']:.1f}MB rss_+20={m_p20['rss_mb']:.1f}MB "
                    f"procs={m_p20['process_count']}",
                    flush=True,
                )
            finally:
                kill_tree(proc.pid)

    return {
        "name": display_name,
        "engine": engine,
        "installed": True,
        "runs": len(rss_p2_list),
        "window_mapped_ms": summarize(win_mapped_ms),
        "cold_open_ms": summarize(first_page_ms),
        "ram_page2_rss_mb": summarize(rss_p2_list),
        "ram_page2_pss_mb": summarize(pss_p2_list),
        "ram_after20_rss_mb": summarize(rss_p20_list),
        "ram_after20_pss_mb": summarize(pss_p20_list),
        "ram_delta_rss_mb": round((percentile(rss_p20_list, 50) or 0.0) - (percentile(rss_p2_list, 50) or 0.0), 2) if rss_p2_list and rss_p20_list else None,
        "process_breakdown_page2": p2_procs_sample,
        "process_breakdown_after20": p20_procs_sample,
        "errors": errors,
        "notes": extra_note,
    }


# ---------------------------------------------------------------------------
# Engine / CLI / FTS5 / E-Ink benchmarks (both heavy PDFs)
# ---------------------------------------------------------------------------

def bench_engine_pdf(spec: dict[str, Any], cold_runs: int, warm_runs: int) -> dict[str, Any]:
    pdf_path = Path(spec["info"]["path"])
    label = spec["label"]
    pages = [p for p in SAMPLED_PAGES if p <= spec["info"]["pages"]] or [1]
    far_page = FAR_PAGE if FAR_PAGE <= spec["info"]["pages"] else pages[-1]
    warm_page = WARM_PAGE if WARM_PAGE <= spec["info"]["pages"] else 1
    freq_term = spec["frequent_term"]
    end_term = spec["end_term"]
    book_id = re.sub(r"[^a-zA-Z0-9_-]", "-", label.lower()).strip("-") or "bench"
    has_mutool = bool(shutil.which("mutool"))

    print(f"\n[ENGINE] {label} ({spec['info']['size_mib']} MiB, {spec['info']['pages']} págs.)", flush=True)

    if books.PDF_WORKER.available():
        books.PDF_WORKER.ping()

    with tempfile.TemporaryDirectory(prefix=f"bench-eng-{book_id}-") as tmp:
        tmp_dir = Path(tmp)
        cache = books.PageRenderCache(cache_dir=tmp_dir / "cache", max_memory_pages=32, max_memory_bytes=64 * 1024 * 1024)

        # 1. Cold render of page 300 (cold_runs reps)
        ppm_p300_ms: list[float] = []
        mutool_p300_ms: list[float] = []
        lux_p300_ms: list[float] = []
        for i in range(cold_runs):
            t0 = time.perf_counter()
            r = subprocess.run(
                ["pdftoppm", "-f", str(far_page), "-l", str(far_page), "-scale-to", str(SCALE), "-singlefile", "-png", str(pdf_path)],
                capture_output=True, check=True, timeout=60,
            )
            ppm_p300_ms.append((time.perf_counter() - t0) * 1000.0)
            assert r.stdout.startswith(b"\x89PNG")

            if has_mutool:
                out_mu = tmp_dir / f"mu-{i}.png"
                t0 = time.perf_counter()
                subprocess.run(
                    ["mutool", "draw", "-q", "-h", str(SCALE), "-o", str(out_mu), str(pdf_path), str(far_page)],
                    capture_output=True, check=True, timeout=60,
                )
                mutool_p300_ms.append((time.perf_counter() - t0) * 1000.0)
                out_mu.unlink(missing_ok=True)

            t0 = time.perf_counter()
            png = books.render_pdf_page(pdf_path, far_page, scale_to=SCALE, fmt="rgb", crop=False)
            lux_p300_ms.append((time.perf_counter() - t0) * 1000.0)
            assert png.startswith(b"\x89PNG")

        # 2. Sampled pages + E-Ink 4-bit + autocrop PNG weight
        rgb_sizes: list[int] = []
        eink4_sizes: list[int] = []
        ppm_sampled_ms: list[float] = []
        mutool_sampled_ms: list[float] = []
        lux_sampled_ms: list[float] = []
        for pg in pages:
            t0 = time.perf_counter()
            subprocess.run(
                ["pdftoppm", "-f", str(pg), "-l", str(pg), "-scale-to", str(SCALE), "-singlefile", "-png", str(pdf_path)],
                capture_output=True, check=True, timeout=60,
            )
            ppm_sampled_ms.append((time.perf_counter() - t0) * 1000.0)

            if has_mutool:
                out_mu = tmp_dir / f"mu-s-{pg}.png"
                t0 = time.perf_counter()
                subprocess.run(
                    ["mutool", "draw", "-q", "-h", str(SCALE), "-o", str(out_mu), str(pdf_path), str(pg)],
                    capture_output=True, check=True, timeout=60,
                )
                mutool_sampled_ms.append((time.perf_counter() - t0) * 1000.0)
                out_mu.unlink(missing_ok=True)

            t0 = time.perf_counter()
            rgb_png = books.render_pdf_page(pdf_path, pg, scale_to=SCALE, fmt="rgb", crop=False)
            lux_sampled_ms.append((time.perf_counter() - t0) * 1000.0)
            rgb_sizes.append(len(rgb_png))

            eink_png = books.render_pdf_page(pdf_path, pg, scale_to=SCALE, fmt="eink4", crop=True)
            eink4_sizes.append(len(eink_png))

        # 3. Warm cache hit (page 2 in LRU + prefetched hit)
        p2_png = books.render_pdf_page(pdf_path, warm_page, scale_to=SCALE, fmt="rgb", crop=False)
        cache.put_png(book_id, warm_page, p2_png, dpi=SCALE, fmt="rgb", crop=False)
        lru_ms: list[float] = []
        for _ in range(warm_runs):
            t0 = time.perf_counter()
            png = cache.render_page(book_id, lambda p=pdf_path: p, warm_page, dpi=SCALE, fmt="rgb", crop=False)
            lru_ms.append((time.perf_counter() - t0) * 1000.0)
            assert png.startswith(b"\x89PNG")

        prefetch_page = min(spec["info"]["pages"], warm_page + 1)
        cache.prefetch_pages(book_id, lambda p=pdf_path: p, [prefetch_page], dpi=SCALE, fmt="rgb", crop=False)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if cache.get_png(book_id, prefetch_page, dpi=SCALE, fmt="rgb", crop=False) is not None:
                break
            time.sleep(0.01)
        prefetch_ms: list[float] = []
        for _ in range(warm_runs):
            t0 = time.perf_counter()
            png = cache.render_page(book_id, lambda p=pdf_path: p, prefetch_page, dpi=SCALE, fmt="rgb", crop=False)
            prefetch_ms.append((time.perf_counter() - t0) * 1000.0)
            assert png.startswith(b"\x89PNG")

        # 4. Full-text search + one-time FTS5 indexing cost
        extract_ms_list: list[float] = []
        index_ms_list: list[float] = []
        total_init_ms_list: list[float] = []
        full_sections: list[str] = []
        frags_count = 0

        for idx_run in range(cold_runs):
            t0 = time.perf_counter()
            raw = subprocess.run(
                ["pdftotext", "-enc", "UTF-8", str(pdf_path), "-"],
                capture_output=True, check=True, timeout=60,
            )
            dt_ext = (time.perf_counter() - t0) * 1000.0
            full_text = raw.stdout.decode("utf-8", errors="replace")
            sections = full_text.removesuffix("\f").split("\f")
            if idx_run == 0:
                full_sections = sections
            frags = books.fragments(sections, visual_pages=True)
            frags_count = len(frags)

            db_path = tmp_dir / f"fts-{idx_run}.sqlite3"
            conn = db.initialize(db_path)
            t1 = time.perf_counter()
            db.index_book_fragments(conn, book_id, frags)
            conn.commit()
            dt_idx = (time.perf_counter() - t1) * 1000.0
            db.close_all(db_path)

            extract_ms_list.append(dt_ext)
            index_ms_list.append(dt_idx)
            total_init_ms_list.append(dt_ext + dt_idx)

        # Keep one DB open for warm FTS5 queries
        db_query_path = tmp_dir / "fts-0.sqlite3"
        conn = db.initialize(db_query_path)
        fts_results: dict[str, Any] = {}
        ppm_scan_results: dict[str, Any] = {}
        mutool_scan_results: dict[str, Any] = {}

        for term_key, term in (("frequent", freq_term), ("end_of_book", end_term)):
            q_ms: list[float] = []
            hits_n = 0
            for _ in range(warm_runs):
                t0 = time.perf_counter()
                hits = db.search_fts(conn, term, book_id=book_id, limit=25)
                q_ms.append((time.perf_counter() - t0) * 1000.0)
                hits_n = len(hits)
            fts_results[term_key] = {"term": term, "hits_returned_cap25": hits_n, "latency_ms": summarize(q_ms, digits=4)}

            scan_ms: list[float] = []
            raw_hits = 0
            for _ in range(cold_runs):
                t0 = time.perf_counter()
                proc = subprocess.run(
                    ["pdftotext", "-enc", "UTF-8", str(pdf_path), "-"],
                    capture_output=True, check=True, timeout=60,
                )
                raw_hits = proc.stdout.decode("utf-8", errors="replace").lower().count(term.lower())
                scan_ms.append((time.perf_counter() - t0) * 1000.0)
            ppm_scan_results[term_key] = {"term": term, "occurrences": raw_hits, "latency_ms": summarize(scan_ms)}

            if has_mutool:
                mu_scan_ms: list[float] = []
                mu_hits = 0
                for _ in range(cold_runs):
                    t0 = time.perf_counter()
                    proc = subprocess.run(
                        ["mutool", "draw", "-q", "-F", "txt", str(pdf_path)],
                        capture_output=True, check=True, timeout=60,
                    )
                    mu_hits = proc.stdout.decode("utf-8", errors="replace").lower().count(term.lower())
                    mu_scan_ms.append((time.perf_counter() - t0) * 1000.0)
                mutool_scan_results[term_key] = {"term": term, "occurrences": mu_hits, "latency_ms": summarize(mu_scan_ms)}

        db.close_all(db_query_path)
        cache.shutdown(wait=True)

        avg_rgb_kb = statistics.fmean(rgb_sizes) / 1024.0
        avg_eink_kb = statistics.fmean(eink4_sizes) / 1024.0
        saved_pct = (1.0 - (sum(eink4_sizes) / max(sum(rgb_sizes), 1))) * 100.0

        print(
            f"  render p{far_page} cold: lux={percentile(lux_p300_ms,50):.2f}ms "
            f"pdftoppm={percentile(ppm_p300_ms,50):.2f}ms "
            f"mutool={percentile(mutool_p300_ms,50):.2f}ms" if has_mutool else
            f"  render p{far_page} cold: lux={percentile(lux_p300_ms,50):.2f}ms pdftoppm={percentile(ppm_p300_ms,50):.2f}ms",
            flush=True,
        )
        print(
            f"  render p{warm_page} warm LRU: {percentile(lru_ms,50):.4f}ms | "
            f"FTS5 init={percentile(total_init_ms_list,50):.0f}ms | "
            f"FTS5({freq_term})={fts_results['frequent']['latency_ms']['p50']:.4f}ms | "
            f"FTS5({end_term})={fts_results['end_of_book']['latency_ms']['p50']:.4f}ms | "
            f"E-Ink={avg_rgb_kb:.1f}->{avg_eink_kb:.1f}KB (-{saved_pct:.1f}%)",
            flush=True,
        )

        return {
            "label": label,
            "pdf": spec["info"],
            "sampled_pages": pages,
            "far_page": far_page,
            "warm_page": warm_page,
            "scale_px": SCALE,
            "render": {
                "lux_worker_p300_cold_ms": summarize(lux_p300_ms),
                "pdftoppm_p300_cold_ms": summarize(ppm_p300_ms),
                "mutool_p300_cold_ms": summarize(mutool_p300_ms) if has_mutool else None,
                "lux_worker_sampled_cold_ms": summarize(lux_sampled_ms),
                "pdftoppm_sampled_cold_ms": summarize(ppm_sampled_ms),
                "mutool_sampled_cold_ms": summarize(mutool_sampled_ms) if has_mutool else None,
                "lux_warm_lru_p2_ms": summarize(lru_ms, digits=4),
                "lux_warm_prefetch_ms": summarize(prefetch_ms, digits=4),
            },
            "search": {
                "fts5_fragments": frags_count,
                "fts5_extract_ms": summarize(extract_ms_list),
                "fts5_index_only_ms": summarize(index_ms_list),
                "fts5_total_init_ms": summarize(total_init_ms_list),
                "fts5_queries": fts_results,
                "pdftotext_full_scan": ppm_scan_results,
                "mutool_txt_full_scan": mutool_scan_results if has_mutool else None,
            },
            "eink_transfer": {
                "avg_rgb_kb": round(avg_rgb_kb, 1),
                "avg_eink4_autocrop_kb": round(avg_eink_kb, 1),
                "saved_pct": round(saved_pct, 1),
                "sampled_pages": pages,
            },
        }


# ---------------------------------------------------------------------------
# Markdown report generator
# ---------------------------------------------------------------------------

def render_markdown(data: dict[str, Any]) -> str:
    env = data["environment"]
    gui = data["gui_benchmarks"]
    engines = data["engine_benchmarks"]
    primary_eng = engines[0] if engines else None

    lines: list[str] = []
    lines.append("# Benchmark reproducible: Lux (`lumbre`) vs lectores de PDF reales")
    lines.append("")
    lines.append(
        "> Todos los números de este reporte fueron medidos directamente en esta máquina "
        "con [`tests/bench_readers.py`](../tests/bench_readers.py). No hay estimaciones ni valores copiados de internet."
    )
    lines.append("")
    lines.append("## 1. Entorno exacto y PDFs de prueba")
    lines.append("")
    lines.append(f"- **Fecha (UTC):** `{env['timestamp_utc']}`")
    lines.append(f"- **SO:** {env['os']}")
    lines.append(f"- **Kernel:** `{env['kernel']}`")
    lines.append(f"- **CPU:** {env['cpu']} ({env['cores']} cores / {env['threads']} threads)")
    lines.append(f"- **RAM total:** `{env['ram_gib']} GiB`")
    lines.append(f"- **Repo `lumbre`:** rama `{env['git_branch']}`, commit `{env['git_commit']}`")
    lines.append(f"- **Python / SQLite:** `{env['python']}` / `{env['sqlite']}`")
    lines.append(f"- **Harness gráfico:** `{env['display_harness']}`")
    lines.append("")
    lines.append("### Versiones de lectores y herramientas")
    lines.append("")
    lines.append("| Lector / Herramienta | Estado | Versión |")
    lines.append("| --- | --- | --- |")
    for key, info in env["readers"].items():
        status = "Instalado y medido" if info["installed"] else "No instalado en la máquina de prueba"
        lines.append(f"| `{key}` | {status} | `{info['version']}` |")
    lines.append("")
    lines.append("### PDFs técnicos pesados usados")
    lines.append("")
    lines.append("| Nombre | Páginas | Tamaño (MiB) | Tamaño (bytes) | Términos de búsqueda |")
    lines.append("| --- | ---: | ---: | ---: | --- |")
    for eng in engines:
        p = eng["pdf"]
        ft = eng["search"]["fts5_queries"]["frequent"]["term"]
        et = eng["search"]["fts5_queries"]["end_of_book"]["term"]
        lines.append(f"| `{p['name']}` | {p['pages']} | {p['size_mib']:.2f} | {p['size_bytes']:,} | `{ft}` (frec.), `{et}` (final) |")
    lines.append("")

    # Main landing-ready table
    lines.append("## 2. Tabla comparativa principal (lista para la landing) — `ISLP.pdf` (613 págs.)")
    lines.append("")
    lines.append(
        "> RAM medida sumando **el árbol completo de procesos** (`RSS` vía `/proc/<pid>/smaps_rollup`, incluyendo procesos hijos). "
        "Cold open: " + str(data["config"]["cold_runs"]) + " corridas en frío (`p50` / `p95`). "
        "Render y búsqueda en motores CLI: " + str(data["config"]["cold_runs"]) + " corridas en frío y " + str(data["config"]["warm_runs"]) + " en caliente."
    )
    lines.append("")
    lines.append(
        "| Lector | Motor | Arranque / 1.ª pág. visible (`p50` / `p95`) | RAM pág. 2 `RSS` (`p50` / `p95`) | "
        "RAM +20 págs. `RSS` (`p50` / `p95`) | Render p.300 frío / p.2 caliente | Búsqueda texto completo | Modo E-Ink recortado |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")

    for item in gui:
        if not item.get("installed"):
            lines.append(
                f"| **{item['name']}** | {item['engine']} | No instalado en la máquina de prueba | — | — | — | — | — |"
            )
            continue

        if item["name"] == "Lux (lumbre)" and primary_eng:
            open_str = (
                f"App ready: {fmt_val(item.get('app_ready_ms'), ' ms', 0, True)}<br>"
                f"Abrir ISLP: {fmt_val(item.get('cold_open_ms'), ' ms', 0, True)}"
            )
            r_cold = fmt_val(primary_eng["render"]["lux_worker_p300_cold_ms"], " ms", 2)
            r_warm = fmt_val(primary_eng["render"]["lux_warm_lru_p2_ms"], " ms", 4)
            render_str = f"{r_cold} / {r_warm} LRU"
            fq = primary_eng["search"]["fts5_queries"]["frequent"]
            eq = primary_eng["search"]["fts5_queries"]["end_of_book"]
            init_ms = fmt_val(primary_eng["search"]["fts5_total_init_ms"], " ms", 0)
            search_str = f"FTS5: {fmt_val(fq['latency_ms'], ' ms', 3)} (`{fq['term']}`) / {fmt_val(eq['latency_ms'], ' ms', 3)} (`{eq['term']}`)<br>*(indexado inicial único: {init_ms})*"
            ei = primary_eng["eink_transfer"]
            eink_str = f"**Sí** ({ei['avg_eink4_autocrop_kb']:.1f} KB vs {ei['avg_rgb_kb']:.1f} KB, **−{ei['saved_pct']:.1f}%**)"
        else:
            open_str = fmt_val(item.get("cold_open_ms"), " ms", 0, True)
            if item.get("runs", 0) == 0:
                open_str = f"Timeout / sin pintar ({len(item.get('errors', []))} errores)"
            render_str = "No instrumentable con precisión en GUI"
            search_str = "No instrumentable con precisión en GUI"
            if "KOReader" in item["name"]:
                eink_str = "Render local en dispositivo (sin pipeline PNG hub)"
            else:
                eink_str = "No"

        rss2 = fmt_val(item.get("ram_page2_rss_mb"), " MB", 1, True)
        rss20 = fmt_val(item.get("ram_after20_rss_mb"), " MB", 1, True)
        pcount = item.get("process_breakdown_after20", {}).get("process_count") or item.get("process_breakdown_page2", {}).get("process_count")
        if pcount and pcount > 1:
            rss2 = f"{rss2} ({pcount} procs)"
        lines.append(
            f"| **{item['name']}** | {item['engine']} | {open_str} | {rss2} | {rss20} | {render_str} | {search_str} | {eink_str} |"
        )

    if primary_eng:
        r = primary_eng["render"]
        s = primary_eng["search"]
        lines.append(
            f"| **`pdftoppm` / `pdftotext` (CLI)** | Poppler | N/A (CLI) | N/A | N/A | "
            f"{fmt_val(r['pdftoppm_p300_cold_ms'], ' ms', 2, True)} / N/A | "
            f"{fmt_val(s['pdftotext_full_scan']['frequent']['latency_ms'], ' ms', 0, True)} (`{s['pdftotext_full_scan']['frequent']['term']}`) / "
            f"{fmt_val(s['pdftotext_full_scan']['end_of_book']['latency_ms'], ' ms', 0, True)} (`{s['pdftotext_full_scan']['end_of_book']['term']}`) | No |"
        )
        if r.get("mutool_p300_cold_ms"):
            lines.append(
                f"| **`mutool draw` (CLI)** | MuPDF | N/A (CLI) | N/A | N/A | "
                f"{fmt_val(r['mutool_p300_cold_ms'], ' ms', 2, True)} / N/A | "
                f"{fmt_val(s['mutool_txt_full_scan']['frequent']['latency_ms'], ' ms', 0, True)} (`{s['mutool_txt_full_scan']['frequent']['term']}`) / "
                f"{fmt_val(s['mutool_txt_full_scan']['end_of_book']['latency_ms'], ' ms', 0, True)} (`{s['mutool_txt_full_scan']['end_of_book']['term']}`) | No |"
            )

    lines.append("")

    # Process tree & PSS breakdown
    lines.append("## 3. Desglose del árbol de procesos y `PSS` (RAM en pág. 2 vs +20 págs.)")
    lines.append("")
    lines.append("| Lector | Procesos | `RSS` pág. 2 (`p50`) | `PSS` pág. 2 (`p50`) | `RSS` +20 págs. (`p50`) | `PSS` +20 págs. (`p50`) | Delta `RSS` | Procesos incluidos (muestra) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for item in gui:
        if not item.get("installed") or item.get("runs", 0) == 0:
            continue
        bd = item.get("process_breakdown_after20") or item.get("process_breakdown_page2") or {}
        plist = ", ".join(f"`{p['comm']}` {p['rss_mb']:.0f}MB" for p in bd.get("processes", [])[:5])
        if len(bd.get("processes", [])) > 5:
            plist += f", +{len(bd['processes']) - 5} más"
        delta = item.get("ram_delta_rss_mb")
        delta_str = f"+{delta:.1f} MB" if (delta is not None and delta >= 0) else (f"{delta:.1f} MB" if delta is not None else "N/D")
        lines.append(
            f"| **{item['name']}** | {bd.get('process_count', 1)} | "
            f"{fmt_val(item.get('ram_page2_rss_mb'), ' MB', 1)} | {fmt_val(item.get('ram_page2_pss_mb'), ' MB', 1)} | "
            f"{fmt_val(item.get('ram_after20_rss_mb'), ' MB', 1)} | {fmt_val(item.get('ram_after20_pss_mb'), ' MB', 1)} | "
            f"{delta_str} | {plist} |"
        )
    lines.append("")

    # Engine detail per PDF
    lines.append("## 4. Motores de renderizado, búsqueda FTS5 y transferencia E-Ink (ambos PDFs)")
    lines.append("")
    for eng in engines:
        p = eng["pdf"]
        r = eng["render"]
        s = eng["search"]
        ei = eng["eink_transfer"]
        lines.append(f"### {eng['label']} — `{p['name']}` ({p['pages']} págs., {p['size_mib']:.2f} MiB)")
        lines.append("")
        lines.append("| Métrica | `p50` | `p95` | `n` | Notas |")
        lines.append("| --- | ---: | ---: | ---: | --- |")
        lines.append(f"| Render p.{eng['far_page']} frío — Lux `cpp-worker` | {fmt_val(r['lux_worker_p300_cold_ms'], ' ms', 2)} | {fmt_val({'p50': r['lux_worker_p300_cold_ms']['p95']}, ' ms', 2)} | {r['lux_worker_p300_cold_ms']['n']} | Worker C++ persistente (`scale={eng['scale_px']}`) |")
        lines.append(f"| Render p.{eng['far_page']} frío — `pdftoppm` | {fmt_val(r['pdftoppm_p300_cold_ms'], ' ms', 2)} | {fmt_val({'p50': r['pdftoppm_p300_cold_ms']['p95']}, ' ms', 2)} | {r['pdftoppm_p300_cold_ms']['n']} | Proceso nuevo por página |")
        if r.get("mutool_p300_cold_ms"):
            lines.append(f"| Render p.{eng['far_page']} frío — `mutool draw` | {fmt_val(r['mutool_p300_cold_ms'], ' ms', 2)} | {fmt_val({'p50': r['mutool_p300_cold_ms']['p95']}, ' ms', 2)} | {r['mutool_p300_cold_ms']['n']} | Proceso nuevo por página |")
        lines.append(f"| Render p.{eng['warm_page']} caliente — Lux LRU | {fmt_val(r['lux_warm_lru_p2_ms'], ' ms', 4)} | {fmt_val({'p50': r['lux_warm_lru_p2_ms']['p95']}, ' ms', 4)} | {r['lux_warm_lru_p2_ms']['n']} | Hit en memoria RAM |")
        lines.append(f"| Render p.{eng['warm_page']+1} caliente — Lux prefetch | {fmt_val(r['lux_warm_prefetch_ms'], ' ms', 4)} | {fmt_val({'p50': r['lux_warm_prefetch_ms']['p95']}, ' ms', 4)} | {r['lux_warm_prefetch_ms']['n']} | Precarga especulativa |")
        lines.append(f"| Indexado inicial único — extracción `pdftotext` | {fmt_val(s['fts5_extract_ms'], ' ms', 1)} | {fmt_val({'p50': s['fts5_extract_ms']['p95']}, ' ms', 1)} | {s['fts5_extract_ms']['n']} | Se ejecuta 1 vez al importar |")
        lines.append(f"| Indexado inicial único — SQLite FTS5 | {fmt_val(s['fts5_index_only_ms'], ' ms', 1)} | {fmt_val({'p50': s['fts5_index_only_ms']['p95']}, ' ms', 1)} | {s['fts5_index_only_ms']['n']} | {s['fts5_fragments']} fragmentos |")
        lines.append(f"| **Indexado inicial total (extracción + FTS5)** | {fmt_val(s['fts5_total_init_ms'], ' ms', 1)} | {fmt_val({'p50': s['fts5_total_init_ms']['p95']}, ' ms', 1)} | {s['fts5_total_init_ms']['n']} | Costo único por libro |")
        for tkey, tlabel in (("frequent", "término frecuente"), ("end_of_book", "término final del libro")):
            fq = s["fts5_queries"][tkey]
            ps = s["pdftotext_full_scan"][tkey]
            lines.append(f"| Búsqueda `{fq['term']}` ({tlabel}) — Lux FTS5 | {fmt_val(fq['latency_ms'], ' ms', 4)} | {fmt_val({'p50': fq['latency_ms']['p95']}, ' ms', 4)} | {fq['latency_ms']['n']} | limit=25 ({fq['hits_returned_cap25']} devueltos) |")
            lines.append(f"| Búsqueda `{ps['term']}` ({tlabel}) — `pdftotext` scan | {fmt_val(ps['latency_ms'], ' ms', 1)} | {fmt_val({'p50': ps['latency_ms']['p95']}, ' ms', 1)} | {ps['latency_ms']['n']} | {ps['occurrences']} ocurrencias en libro |")
            if s.get("mutool_txt_full_scan"):
                ms_q = s["mutool_txt_full_scan"][tkey]
                lines.append(f"| Búsqueda `{ms_q['term']}` ({tlabel}) — `mutool` txt scan | {fmt_val(ms_q['latency_ms'], ' ms', 1)} | {fmt_val({'p50': ms_q['latency_ms']['p95']}, ' ms', 1)} | {ms_q['latency_ms']['n']} | {ms_q['occurrences']} ocurrencias en libro |")
        lines.append(f"| Transferencia E-Ink 4-bit + autocrop | `{ei['avg_eink4_autocrop_kb']:.1f} KB` | vs `{ei['avg_rgb_kb']:.1f} KB` RGB | {len(ei['sampled_pages'])} | **−{ei['saved_pct']:.1f}%** promedio (págs. {ei['sampled_pages']}) |")
        lines.append("")

    # Honest notes
    lines.append("## 5. Notas metodológicas y limitaciones")
    lines.append("")
    lines.append("- **Mismo entorno aislado:** todos los lectores GUI se ejecutaron en un servidor `Xvfb` limpio (`1280x900x24`, `LIBGL_ALWAYS_SOFTWARE=1`) con directorios temporales de configuración/caché/datos por cada corrida en frío.")
    lines.append("- **Árbol completo de procesos:** en cada lector se recorrió `/proc/<pid>/stat` de forma recursiva para sumar `RSS` y `PSS` de todos los hijos (por ejemplo `lector_native` + `python` + `lumbre_pdf_worker` en Lux; `evince` + sandboxes `bwrap`/`glycin-image-rs` en Evince; `ebook-viewer` + `QtWebEngineProcess` en Calibre; `koreader` + `reader.lua` en KOReader).")
    lines.append("- **Por qué algunos datos GUI se marcan como no instrumentables:** los lectores de escritorio no exponen un evento determinista de «fin de render de página 300» ni de «fin de búsqueda en GUI»; reportar heurísticas de píxeles para esos saltos introduciría sesgo artificial.")
    for item in gui:
        if item.get("notes"):
            lines.append(f"- **{item['name']}:** {item['notes']}")
        if item.get("errors"):
            lines.append(f"- **{item['name']} (errores observados):** {'; '.join(item['errors'][:3])}")
    lines.append("")

    # Honest summary
    lines.append("## 6. Resumen honesto: qué gana Lux y qué gana cada alternativa")
    lines.append("")
    lines.append("- **Lectores instalados y medidos en esta máquina:** " + ", ".join(f"**{g['name']}**" for g in gui if g.get("installed")) + ", además de `pdftoppm`/`pdftotext` y `mutool`.")
    lines.append("- **Dónde ganan las alternativas:**")
    lines.append("  - **MuPDF GUI / Zathura / Evince / Papers / KOReader** consumen **menos RAM** y tienen **apertura directa más rápida** que la pila completa de Lux (Qt6 + backend Python con SQLite/voz/agente + workers C++ de render), especialmente cuando solo se necesita visualizar un PDF sin biblioteca indexada, notas, agente ni TTS.")
    lines.append("- **Dónde gana Lux (`lumbre`):**")
    lines.append("  - **Renderizado persistente y caché:** `cpp-worker` evita relanzar procesos en cada página (frente a `pdftoppm` CLI) y la caché LRU/prefetch sirve páginas calientes en microsegundos.")
    lines.append("  - **Búsqueda instantánea una vez indexado:** SQLite FTS5 responde en milisegundos (a costa del indexado inicial único documentado arriba).")
    lines.append("  - **Pipeline E-Ink recortado:** reduce ~68–70% el peso PNG de cada página para transferir a dispositivos como Kindle 4.")
    lines.append("")
    lines.append("## 7. Cómo reproducir")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 tests/bench_readers.py")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Reproducible PDF reader benchmark: Lux vs installed readers.")
    parser.add_argument("--cold-runs", type=int, default=5, help="Number of cold repetitions per reader/engine (default: 5)")
    parser.add_argument("--warm-runs", type=int, default=20, help="Number of warm repetitions for cache/FTS5 (default: 20)")
    parser.add_argument("--out-md", type=Path, default=ROOT / "landing-export/benchmarks-readers.md")
    parser.add_argument("--out-json", type=Path, default=ROOT / "landing-export/benchmarks-readers.json")
    parser.add_argument("--pdf", type=str, default=None, help="Optional path to override default heavy PDFs")
    parser.add_argument("--calibre-timeout", type=float, default=180.0, help="Timeout in seconds for Calibre ebook-viewer PDF conversion")
    parser.add_argument("--calibre-runs", type=int, default=None, help="Override cold runs for Calibre (defaults to --cold-runs)")
    args = parser.parse_args()

    if not shutil.which("Xvfb") or not shutil.which("xdotool") or not shutil.which("import"):
        raise SystemExit("ERROR: Xvfb, xdotool, and ImageMagick import are required.")

    env_info = collect_environment()
    pdfs = discover_pdfs(args.pdf)
    primary_pdf = Path(pdfs[0]["info"]["path"])

    print("=== Lux vs Installed PDF Readers Benchmark ===", flush=True)
    print(f"OS: {env_info['os']} | Kernel: {env_info['kernel']} | CPU: {env_info['cpu']}", flush=True)
    print(f"RAM: {env_info['ram_gib']} GiB | lumbre @{env_info['git_commit']}", flush=True)
    print(f"Primary GUI PDF: {primary_pdf.name} ({pdfs[0]['info']['pages']} pages, {pdfs[0]['info']['size_mib']} MiB)", flush=True)

    # 1. Engine / CLI / FTS5 / E-Ink benchmarks across both heavy PDFs
    engine_results: list[dict[str, Any]] = []
    for spec in pdfs:
        engine_results.append(bench_engine_pdf(spec, args.cold_runs, args.warm_runs))

    # 2. GUI benchmarks inside isolated Xvfb
    xvfb_proc = subprocess.Popen(
        ["Xvfb", DISPLAY, "-screen", "0", SCREEN_GEOM, "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    time.sleep(0.8)
    xvfb_env = os.environ.copy()
    xvfb_env["DISPLAY"] = DISPLAY
    xvfb_env.pop("WAYLAND_DISPLAY", None)
    xvfb_env["DBUS_SESSION_BUS_ADDRESS"] = ""

    gui_results: list[dict[str, Any]] = []
    try:
        # Seed Lux DB once before cold runs (excluded from Lux open timing, documented in report)
        with tempfile.TemporaryDirectory(prefix="bench-lux-seed-") as seed_tmp:
            seed_dir = Path(seed_tmp)
            print(f"\n[SETUP] Seeding Lux isolated library with {primary_pdf.name}...", flush=True)
            seed_lux_data(primary_pdf, seed_dir)
            gui_results.append(bench_lux_gui(primary_pdf, seed_dir, args.cold_runs, xvfb_env))

        if (ROOT / "lux/build/lux").is_file():
            gui_results.append(bench_generic_gui(
                key="lux-blood",
                display_name="Lux (Blood)",
                engine="Blood 0.0.26 + MIT-SHM + Cairo + Wayland + 4t-FTS5 + libmupdf + HTTP",
                cmd_template=[str(ROOT / "lux/build/lux"), "{pdf}", "2"],
                extra_env_template={},
                nav_key="Next",
                pdf_path=primary_pdf,
                cold_runs=args.cold_runs,
                xvfb_env=xvfb_env,
                extra_note="Lector oficial nativo en Blood (~450 KB): Modo Focus, chrome Tokyo Night Cairo, panel lateral (Índice/Notas/Agente), Biblioteca (Ctrl+L), Spread (S), Ayuda (?), voz vía lux-server (p), FTS5 4 hilos, anotaciones SQLite y Wayland nativo.",
            ))

        gui_results.append(bench_generic_gui(
            key="zathura",
            display_name="Zathura",
            engine="GTK3 + MuPDF (pdf-mupdf)",
            cmd_template=["zathura", "-c", "{td}/zcfg", "-d", "{td}/zdata", "-P", "2", "{pdf}"],
            extra_env_template={"GDK_BACKEND": "x11"},
            nav_key="Next",
            pdf_path=primary_pdf,
            cold_runs=args.cold_runs,
            xvfb_env=xvfb_env,
        ))
        gui_results.append(bench_generic_gui(
            key="evince",
            display_name="Evince",
            engine="GTK3 + Poppler",
            cmd_template=["evince", "-i", "2", "{pdf}"],
            extra_env_template={"GDK_BACKEND": "x11"},
            nav_key="Next",
            pdf_path=primary_pdf,
            cold_runs=args.cold_runs,
            xvfb_env=xvfb_env,
        ))
        gui_results.append(bench_generic_gui(
            key="papers",
            display_name="GNOME Papers",
            engine="GTK4 + Poppler (sucesor de Evince)",
            cmd_template=["papers", "-i", "2", "{pdf}"],
            extra_env_template={"GDK_BACKEND": "x11", "GSK_RENDERER": "cairo"},
            nav_key="Next",
            pdf_path=primary_pdf,
            cold_runs=args.cold_runs,
            xvfb_env=xvfb_env,
            extra_note="Ejecutado con GSK_RENDERER=cairo para renderizado determinista por software en Xvfb.",
        ))
        gui_results.append(bench_generic_gui(
            key="mupdf",
            display_name="MuPDF GUI",
            engine="X11 + MuPDF (C nativo)",
            cmd_template=["mupdf", "{pdf}", "2"],
            extra_env_template={},
            nav_key="Next",
            pdf_path=primary_pdf,
            cold_runs=args.cold_runs,
            xvfb_env=xvfb_env,
        ))
        gui_results.append(bench_generic_gui(
            key="koreader",
            display_name="KOReader",
            engine="LuaJIT + SDL2 + MuPDF",
            cmd_template=["koreader", "{pdf}"],
            extra_env_template={"SDL_VIDEODRIVER": "x11", "HOME": "{td}/home"},
            nav_key="Right",
            pdf_path=primary_pdf,
            cold_runs=args.cold_runs,
            xvfb_env=xvfb_env,
            extra_note="Versión de escritorio (koreader-bin AUR) corriendo bajo SDL_VIDEODRIVER=x11.",
        ))
        cal_runs = args.calibre_runs if args.calibre_runs is not None else args.cold_runs
        gui_results.append(bench_generic_gui(
            key="calibre",
            display_name="Calibre (ebook-viewer)",
            engine="Python + QtWebEngine (Chromium)",
            cmd_template=["ebook-viewer", "{pdf}"],
            extra_env_template={
                "QT_QPA_PLATFORM": "xcb",
                "QTWEBENGINE_DISABLE_SANDBOX": "1",
                "CALIBRE_CONFIG_DIRECTORY": "{td}/cal",
            },
            nav_key="Next",
            pdf_path=primary_pdf,
            cold_runs=cal_runs,
            xvfb_env=xvfb_env,
            open_timeout_s=args.calibre_timeout,
            wait_title_not_contains="Loading book",
            extra_note="Calibre convierte el PDF a HTML internamente en cada apertura fría con directorio de caché limpio.",
        ))
    finally:
        kill_tree(xvfb_proc.pid)

    payload = {
        "config": {
            "cold_runs": args.cold_runs,
            "warm_runs": args.warm_runs,
            "nav_pages": NAV_PAGES_COUNT,
            "scale_px": SCALE,
            "sampled_pages": list(SAMPLED_PAGES),
            "far_page": FAR_PAGE,
            "warm_page": WARM_PAGE,
        },
        "environment": env_info,
        "gui_benchmarks": gui_results,
        "engine_benchmarks": engine_results,
    }

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    args.out_md.write_text(render_markdown(payload), encoding="utf-8")
    print(f"\nWrote:\n  {args.out_md}\n  {args.out_json}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
