"""Head-to-head heavy-PDF benchmarks: Lumbre vs installed system PDF engines.

Benchmarks Lumbre directly against installed CLI tools (`pdftoppm`, `pdftotext`,
and `mutool` when available) on real heavy PDFs in `/home/spogus/Downloads/`
(`ISLP.pdf` and `Introduction to Probability`), gracefully falling back to a
generated synthetic multi-page PDF if those files are absent.

Run directly:
    python3 tests/bench_head_to_head.py
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import books  # noqa: E402
import db  # noqa: E402

DOWNLOADS = Path.home() / 'Downloads'
SCALE = 1500
TARGET_PAGES = (1, 50, 150, 300, 450)
WARM_ITERS = 50
FTS_ITERS = 100
LOCATE_WARM_ITERS = 100


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _stats(samples: list[float]) -> tuple[float, float, float]:
    return (
        _percentile(samples, 50),
        _percentile(samples, 95),
        statistics.fmean(samples) if samples else 0.0,
    )


def _fmt_speedup(base_ms: float, cand_ms: float) -> str:
    if cand_ms <= 0.0005:
        return f'{base_ms / max(cand_ms, 1e-6):,.0f}x'
    ratio = base_ms / cand_ms
    if ratio >= 100:
        return f'{ratio:,.0f}x'
    if ratio >= 10:
        return f'{ratio:.1f}x'
    return f'{ratio:.2f}x'


def _pdf_page_count(pdf_path: Path) -> int:
    if not shutil.which('pdfinfo'):
        return 0
    proc = subprocess.run(
        ['pdfinfo', str(pdf_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        return 0
    m = re.search(r'^Pages:\s+(\d+)', proc.stdout, flags=re.MULTILINE)
    return int(m.group(1)) if m else 0


def _tool_version(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
        text = (proc.stdout or proc.stderr or '').strip()
        return text.splitlines()[0] if text else 'unknown'
    except Exception:
        return 'unavailable'


def _make_synthetic_pdf(path: Path, pages: int = 120) -> Path:
    """Create a valid multi-page synthetic PDF when Downloads PDFs are missing."""
    objects: list[bytes] = []
    kids = [f'{3 + p * 2} 0 R'.encode() for p in range(pages)]
    font_obj_num = 3 + pages * 2
    objects.append(b'<< /Type /Catalog /Pages 2 0 R >>')
    objects.append(b'<< /Type /Pages /Kids [' + b' '.join(kids) + b'] /Count ' + str(pages).encode() + b' >>')
    for p in range(1, pages + 1):
        content_num = 3 + (p - 1) * 2 + 1
        lines = [
            f'BT /F1 18 Tf 54 740 Td (Synthetic Heavy Benchmark Page {p}) Tj ET',
            'BT /F1 11 Tf 54 700 Td (Linear regression estimates conditional expectations using least squares.) Tj ET',
            'BT /F1 11 Tf 54 680 Td (Logistic regression models probabilities through the sigmoid transformation.) Tj ET',
            'BT /F1 11 Tf 54 660 Td (Cross validation and bootstrap resampling quantify prediction variance.) Tj ET',
            'BT /F1 11 Tf 54 640 Td (Bayes theorem updates prior beliefs into posterior distributions.) Tj ET',
        ]
        stream = '\n'.join(lines).encode('ascii')
        objects.append(
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
            + f'/Resources << /Font << /F1 {font_obj_num} 0 R >> >> /Contents {content_num} 0 R >>'.encode()
        )
        objects.append(f'<< /Length {len(stream)} >>stream\n'.encode() + stream + b'\nendstream')
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')

    out = bytearray(b'%PDF-1.4\n')
    offsets: list[int] = []
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f'{idx} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
    for off in offsets:
        out += f'{off:010d} 00000 n \n'.encode()
    out += f'trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    path.write_bytes(bytes(out))
    return path


def _discover_pdfs(tmp_dir: Path) -> list[dict]:
    found: list[dict] = []
    islp = DOWNLOADS / 'ISLP.pdf'
    if islp.is_file():
        found.append({
            'label': 'ISLP.pdf',
            'path': islp,
            'queries': ['regression', 'logistic', 'bootstrap', 'cross-validation'],
        })
    prob_matches = sorted(DOWNLOADS.glob('*Introduction to Probability*.pdf'))
    if prob_matches:
        found.append({
            'label': 'Intro to Probability',
            'path': prob_matches[0],
            'queries': ['probability', 'distribution', 'Bayes', 'variance'],
        })
    if not found:
        synth = _make_synthetic_pdf(tmp_dir / 'synthetic_heavy.pdf', pages=120)
        found.append({
            'label': 'synthetic_heavy.pdf (fallback)',
            'path': synth,
            'queries': ['regression', 'sigmoid', 'bootstrap', 'Bayes'],
        })
    return found


def _select_pages(page_count: int) -> list[int]:
    if page_count <= 0:
        return [1]
    selected = [p for p in TARGET_PAGES if p <= page_count]
    if not selected:
        selected = [1]
    return selected


def _pick_sample_phrase(pdf_path: Path, page: int) -> str | None:
    """Extract a real contiguous 3-5 word phrase from `page` via pdftotext -bbox."""
    if not shutil.which('pdftotext'):
        return None
    proc = subprocess.run(
        ['pdftotext', '-bbox', '-f', str(page), '-l', str(page), str(pdf_path), '-'],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        return None
    words = [
        w.strip()
        for w in re.findall(r'<word [^>]*>([^<]+)</word>', proc.stdout)
        if re.search(r'[A-Za-z0-9]', w)
    ]
    # Filter out XML entity artifacts so phrase matches cleanly in fragment_location.
    words = [w for w in words if '&' not in w and '<' not in w and '>' not in w]
    if len(words) >= 5:
        mid = min(len(words) - 4, max(0, len(words) // 3))
        return ' '.join(words[mid:mid + 4])
    if len(words) >= 2:
        return ' '.join(words[:min(4, len(words))])
    return None


def _run_pdftoppm_png(pdf_path: Path, page: int, scale: int) -> tuple[float, bytes]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        ['pdftoppm', '-f', str(page), '-l', str(page), '-scale-to', str(scale), '-singlefile', '-png', str(pdf_path)],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return (time.perf_counter() - t0) * 1000.0, proc.stdout


def _run_mutool_png(pdf_path: Path, page: int, scale: int, out_path: Path) -> tuple[float, int]:
    t0 = time.perf_counter()
    subprocess.run(
        ['mutool', 'draw', '-q', '-h', str(scale), '-o', str(out_path), str(pdf_path), str(page)],
        capture_output=True,
        check=True,
        timeout=60,
    )
    ms = (time.perf_counter() - t0) * 1000.0
    size = out_path.stat().st_size if out_path.is_file() else 0
    return ms, size


def _bench_book(spec: dict, tmp_dir: Path, has_mutool: bool) -> None:
    pdf_path: Path = spec['path']
    label: str = spec['label']
    size_mb = pdf_path.stat().st_size / (1024 * 1024)
    page_count = _pdf_page_count(pdf_path)
    pages = _select_pages(page_count)
    book_id = re.sub(r'[^a-zA-Z0-9_-]', '-', label.lower()).strip('-') or 'bench'

    print(f'\n=== {label} ({size_mb:.1f} MB, {page_count or "?"} pages) — pages {pages} ===')

    # Ensure C++ worker is spawned before timing page 1 vs subsequent uncached renders.
    worker_label = 'cpp-worker (poppler-cpp)' if books.PDF_WORKER.available() else 'pdftoppm fallback'
    if books.PDF_WORKER.available():
        books.PDF_WORKER.ping()

    # 1. Cold page renders: Lumbre worker vs pdftoppm CLI (and optional mutool)
    lumbre_cold_ms: list[float] = []
    pdftoppm_cold_ms: list[float] = []
    mutool_cold_ms: list[float] = []
    rgb_sizes: list[int] = []
    eink4_sizes: list[int] = []

    cache_dir = tmp_dir / f'cache-{book_id}'
    cache = books.PageRenderCache(cache_dir=cache_dir, max_memory_pages=32, max_memory_bytes=64 * 1024 * 1024)

    for page in pages:
        # pdftoppm fresh process
        dt_ppm, ppm_png = _run_pdftoppm_png(pdf_path, page, SCALE)
        pdftoppm_cold_ms.append(dt_ppm)
        assert ppm_png.startswith(b'\x89PNG')

        # optional mutool fresh process
        if has_mutool:
            dt_mu, _ = _run_mutool_png(pdf_path, page, SCALE, tmp_dir / f'{book_id}-p{page}.mutool.png')
            mutool_cold_ms.append(dt_mu)

        # Lumbre cold uncached render (direct render_pdf_page -> persistent C++ worker)
        t0 = time.perf_counter()
        lumbre_png = books.render_pdf_page(pdf_path, page, scale_to=SCALE, fmt='rgb', crop=False)
        lumbre_cold_ms.append((time.perf_counter() - t0) * 1000.0)
        assert lumbre_png.startswith(b'\x89PNG')
        rgb_sizes.append(len(lumbre_png))

        # Populate LRU cache with the rendered RGB page
        cache.put_png(book_id, page, lumbre_png, dpi=SCALE, fmt='rgb', crop=False)

        # E-Ink 4-bit + autocrop render
        eink4_png = books.render_pdf_page(pdf_path, page, scale_to=SCALE, fmt='eink4', crop=True)
        assert eink4_png.startswith(b'\x89PNG')
        eink4_sizes.append(len(eink4_png))

    # 2. Warm cached render: LRU hit & speculative prefetch hit
    lru_ms: list[float] = []
    for i in range(WARM_ITERS):
        page = pages[i % len(pages)]
        t0 = time.perf_counter()
        png = cache.render_page(book_id, lambda p=pdf_path: p, page, dpi=SCALE, fmt='rgb', crop=False)
        lru_ms.append((time.perf_counter() - t0) * 1000.0)
        assert png.startswith(b'\x89PNG')

    prefetch_pages = [p + 1 for p in pages if page_count == 0 or (p + 1) <= page_count]
    if not prefetch_pages:
        prefetch_pages = pages[:]
    cache.prefetch_pages(book_id, lambda p=pdf_path: p, prefetch_pages, dpi=SCALE, fmt='rgb', crop=False)
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if all(cache.get_png(book_id, p, dpi=SCALE, fmt='rgb', crop=False) is not None for p in prefetch_pages):
            break
        time.sleep(0.01)

    prefetch_ms: list[float] = []
    for i in range(WARM_ITERS):
        page = prefetch_pages[i % len(prefetch_pages)]
        t0 = time.perf_counter()
        png = cache.render_page(book_id, lambda p=pdf_path: p, page, dpi=SCALE, fmt='rgb', crop=False)
        prefetch_ms.append((time.perf_counter() - t0) * 1000.0)
        assert png.startswith(b'\x89PNG')

    # Print render table
    ppm_p50, ppm_p95, _ = _stats(pdftoppm_cold_ms)
    lum_p50, lum_p95, _ = _stats(lumbre_cold_ms)
    lru_p50, lru_p95, _ = _stats(lru_ms)
    pre_p50, pre_p95, _ = _stats(prefetch_ms)

    print(f'{"Metric":<42} {"p50 (ms)":>10} {"p95 (ms)":>10} {"vs baseline":>14}')
    print('-' * 79)
    print(f'{"pdftoppm cold (fresh proc, scale=1500)":<42} {ppm_p50:>10.2f} {ppm_p95:>10.2f} {"1.00x":>14}')
    if has_mutool and mutool_cold_ms:
        mu_p50, mu_p95, _ = _stats(mutool_cold_ms)
        print(f'{"mutool draw cold (fresh proc)":<42} {mu_p50:>10.2f} {mu_p95:>10.2f} {_fmt_speedup(ppm_p50, mu_p50):>14}')
    print(f'{f"Lumbre cold ({worker_label})":<42} {lum_p50:>10.2f} {lum_p95:>10.2f} {_fmt_speedup(ppm_p50, lum_p50):>14}')
    print(f'{"Lumbre warm (LRU cache hit)":<42} {lru_p50:>10.4f} {lru_p95:>10.4f} {_fmt_speedup(ppm_p50, lru_p50):>14}')
    print(f'{"Lumbre warm (prefetched hit)":<42} {pre_p50:>10.4f} {pre_p95:>10.4f} {_fmt_speedup(ppm_p50, pre_p50):>14}')

    # E-Ink 4-bit + autocrop savings
    avg_rgb = statistics.fmean(rgb_sizes)
    avg_eink = statistics.fmean(eink4_sizes)
    saved_pct = (1.0 - (sum(eink4_sizes) / max(sum(rgb_sizes), 1))) * 100.0
    print(
        f'{"E-Ink 4-bit + autocrop PNG":<42} '
        f'{avg_rgb / 1024:>7.1f} KB -> {avg_eink / 1024:>6.1f} KB  '
        f'saved={saved_pct:5.1f}%'
    )

    # 3. Text search: pdftotext full scan vs Lumbre SQLite FTS5 warm query
    t0 = time.perf_counter()
    raw_proc = subprocess.run(
        ['pdftotext', '-enc', 'UTF-8', str(pdf_path), '-'],
        capture_output=True,
        check=True,
        timeout=60,
    )
    extract_ms = (time.perf_counter() - t0) * 1000.0
    full_text = raw_proc.stdout.decode('utf-8', errors='replace')
    sections = full_text.removesuffix('\f').split('\f')

    # Measure full cold scan (pdftotext subprocess + substring count) for each query
    scan_ms: list[float] = []
    valid_queries: list[str] = []
    for q in spec['queries']:
        t0 = time.perf_counter()
        proc = subprocess.run(
            ['pdftotext', '-enc', 'UTF-8', str(pdf_path), '-'],
            capture_output=True,
            check=True,
            timeout=60,
        )
        needle = q.lower()
        hits_count = proc.stdout.decode('utf-8', errors='replace').lower().count(needle)
        scan_ms.append((time.perf_counter() - t0) * 1000.0)
        if hits_count > 0:
            valid_queries.append(q)
    if not valid_queries:
        valid_queries = [spec['queries'][0]]

    # Build SQLite FTS5 index (respecting books.fragments() limit safely)
    frags: list[dict] = []
    frag_note = ''
    try:
        frags = books.fragments(sections, visual_pages=True)
    except ValueError:
        # Fallback if a huge book exceeds books.fragments()'s 60,000-fragment cap
        for p_idx, raw_page in enumerate(sections, 1):
            cleaned = ' '.join(raw_page.split())
            if cleaned:
                frags.append({'page': p_idx, 'text': cleaned[:2000]})
        frag_note = ' (1 frag/page fallback)'

    db_path = tmp_dir / f'fts-{book_id}.sqlite3'
    conn = db.initialize(db_path)
    t0 = time.perf_counter()
    db.index_book_fragments(conn, book_id, frags)
    conn.commit()
    fts_index_ms = (time.perf_counter() - t0) * 1000.0

    fts_ms: list[float] = []
    fts_hits_total = 0
    for i in range(FTS_ITERS):
        q = valid_queries[i % len(valid_queries)]
        t0 = time.perf_counter()
        hits = db.search_fts(conn, q, book_id=book_id, limit=25)
        fts_ms.append((time.perf_counter() - t0) * 1000.0)
        fts_hits_total += len(hits)
    db.close_all(db_path)

    scan_p50, scan_p95, _ = _stats(scan_ms)
    fts_p50, fts_p95, _ = _stats(fts_ms)
    print(f'{"pdftotext full-book scan (fresh proc)":<42} {scan_p50:>10.2f} {scan_p95:>10.2f} {"1.00x":>14}')
    print(
        f'{"Lumbre SQLite FTS5 warm query":<42} {fts_p50:>10.4f} {fts_p95:>10.4f} '
        f'{_fmt_speedup(scan_p50, fts_p50):>14}'
    )
    print(
        f'  (extract={extract_ms:.0f} ms, index={fts_index_ms:.0f} ms, '
        f'frags={len(frags)}{frag_note}, avg_hits={fts_hits_total / FTS_ITERS:.1f})'
    )

    # 4. /locate word bbox: raw pdftotext -bbox vs Lumbre cold & warm
    bbox_ms: list[float] = []
    loc_cold_ms: list[float] = []
    loc_warm_ms: list[float] = []
    matched_cases: list[tuple[int, str]] = []

    for page in pages:
        phrase = _pick_sample_phrase(pdf_path, page)
        if not phrase:
            continue
        t0 = time.perf_counter()
        proc = subprocess.run(
            ['pdftotext', '-bbox', '-f', str(page), '-l', str(page), str(pdf_path), '-'],
            capture_output=True,
            check=True,
            timeout=30,
        )
        bbox_ms.append((time.perf_counter() - t0) * 1000.0)
        assert b'<page ' in proc.stdout

        books.DEFAULT_PAGE_CACHE.clear()
        t0 = time.perf_counter()
        rect = books.fragment_location(pdf_path, page, phrase, book_id=book_id)
        dt_cold = (time.perf_counter() - t0) * 1000.0
        if rect is not None:
            loc_cold_ms.append(dt_cold)
            matched_cases.append((page, phrase))

    if matched_cases:
        # Warm cache for matched pages (note: clear already happened; warm once before timing loop)
        for page, phrase in matched_cases:
            books.fragment_location(pdf_path, page, phrase, book_id=book_id)
        for i in range(LOCATE_WARM_ITERS):
            page, phrase = matched_cases[i % len(matched_cases)]
            t0 = time.perf_counter()
            rect = books.fragment_location(pdf_path, page, phrase, book_id=book_id)
            loc_warm_ms.append((time.perf_counter() - t0) * 1000.0)
            assert rect is not None

        bb_p50, bb_p95, _ = _stats(bbox_ms)
        lc_p50, lc_p95, _ = _stats(loc_cold_ms)
        lw_p50, lw_p95, _ = _stats(loc_warm_ms)
        print(f'{"pdftotext -bbox (fresh proc, 1 page)":<42} {bb_p50:>10.2f} {bb_p95:>10.2f} {"1.00x":>14}')
        print(
            f'{"Lumbre /locate cold (words + size)":<42} {lc_p50:>10.2f} {lc_p95:>10.2f} '
            f'{_fmt_speedup(bb_p50, lc_p50):>14}'
        )
        print(
            f'{"Lumbre /locate warm (cached words+size)":<42} {lw_p50:>10.4f} {lw_p95:>10.4f} '
            f'{_fmt_speedup(bb_p50, lw_p50):>14}'
        )
    else:
        print('{"/locate benchmark":<42} SKIPPED (no text phrases matched on sampled pages)')

    books.DEFAULT_PAGE_CACHE.clear()
    cache.shutdown(wait=True)


def main() -> int:
    has_pdftoppm = bool(shutil.which('pdftoppm'))
    has_pdftotext = bool(shutil.which('pdftotext'))
    has_mutool = bool(shutil.which('mutool'))

    if not has_pdftoppm or not has_pdftotext:
        print('ERROR: pdftoppm and pdftotext are required for head-to-head benchmarks.', file=sys.stderr)
        return 1

    print('Lumbre Head-to-Head Heavy-PDF Benchmark')
    print(f'  host:         {platform.system()} {platform.machine()} | Python {platform.python_version()}')
    print(f'  sqlite:       {sqlite3.sqlite_version}')
    print(f'  lumbre worker:{ " cpp-worker (poppler-cpp)" if books.PDF_WORKER.available() else " unavailable (fallback)" }')
    print(f'  pdftoppm:     {_tool_version(["pdftoppm", "-v"])}')
    print(f'  pdftotext:    {_tool_version(["pdftotext", "-v"])}')
    print(f'  mutool:       {_tool_version(["mutool", "-v"]) if has_mutool else "not installed (skipped)"}')
    print(f'  scale:        {SCALE}px longest edge | warm iters={WARM_ITERS} | FTS iters={FTS_ITERS} | locate iters={LOCATE_WARM_ITERS}')

    with tempfile.TemporaryDirectory(prefix='lumbre-h2h-') as tmp:
        tmp_dir = Path(tmp)
        for spec in _discover_pdfs(tmp_dir):
            _bench_book(spec, tmp_dir, has_mutool)

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
