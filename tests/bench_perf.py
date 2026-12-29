"""Reproducible performance benchmarks for Lumbre storage, cache, and prefetch layers.

Run directly:
    python3 tests/bench_perf.py
"""
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for candidate in (ROOT, TESTS):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import books  # noqa: E402
import db  # noqa: E402
import narration  # noqa: E402
import shelf  # noqa: E402


def _percentile(samples, pct):
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _fmt_row(name, samples_ms, note=''):
    p50 = _percentile(samples_ms, 50)
    p95 = _percentile(samples_ms, 95)
    p99 = _percentile(samples_ms, 99)
    mean = statistics.fmean(samples_ms) if samples_ms else 0.0
    print(f'{name:<34} p50={p50:7.3f} ms  p95={p95:7.3f} ms  p99={p99:7.3f} ms  mean={mean:7.3f} ms  {note}')


def _rss_mb():
    try:
        status = Path('/proc/self/status').read_text(encoding='utf-8')
        rss_kb = hwm_kb = 0
        for line in status.splitlines():
            if line.startswith('VmRSS:'):
                rss_kb = int(line.split()[1])
            elif line.startswith('VmHWM:'):
                hwm_kb = int(line.split()[1])
        return rss_kb / 1024.0, hwm_kb / 1024.0
    except OSError:
        return 0.0, 0.0


def _make_multipage_pdf(pages=4):
    """Build a valid multi-page PDF without external dependencies."""
    objects = []
    kids = []
    for p in range(pages):
        page_obj_num = 3 + p * 2
        kids.append(f'{page_obj_num} 0 R'.encode())
    font_obj_num = 3 + pages * 2
    objects.append(b'<< /Type /Catalog /Pages 2 0 R >>')
    objects.append(b'<< /Type /Pages /Kids [' + b' '.join(kids) + b'] /Count ' + str(pages).encode() + b' >>')
    for p in range(1, pages + 1):
        content_num = 3 + (p - 1) * 2 + 1
        stream = (
            f'BT /F1 16 Tf 50 720 Td '
            f'(Pagina {p}: sesgo cognitivo y regresion logistica en lectura asistida.) Tj ET'
        ).encode()
        objects.append(
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
            + f'/Resources << /Font << /F1 {font_obj_num} 0 R >> >> /Contents {content_num} 0 R >>'.encode()
        )
        objects.append(f'<< /Length {len(stream)} >>stream\n'.encode() + stream + b'\nendstream')
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')

    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
    out += b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets)
    out += f'trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    return out


def bench_fts5(tmp_dir):
    db_path = tmp_dir / 'bench.sqlite3'
    conn = db.initialize(db_path)
    sample_sentences = [
        'La regresión logística estima una probabilidad entre cero y uno.',
        'El sesgo de confirmación aparece cuando buscamos evidencia favorable.',
        'En esta página analizamos la memoria de trabajo y la atención sostenida.',
        'Una pregunta oportuna cambia completamente la profundidad de la lectura.',
        'Los índices invertidos con tokenización Unicode aceleran la búsqueda local.',
    ]
    fragments = [
        {'page': (i // 5) + 1, 'text': f'{sample_sentences[i % len(sample_sentences)]} Fragmento {i}.'}
        for i in range(2000)
    ]
    t0 = time.perf_counter()
    db.index_book_fragments(conn, 'bench-book', fragments)
    conn.commit()
    index_ms = (time.perf_counter() - t0) * 1000.0

    queries = ['pagina', 'página', 'sesgo confirmacion', 'regresion logistica', 'busqueda local']
    samples = []
    for i in range(200):
        q = queries[i % len(queries)]
        t1 = time.perf_counter()
        hits = db.search_fts(conn, q, book_id='bench-book', limit=25)
        samples.append((time.perf_counter() - t1) * 1000.0)
        assert hits, f'No FTS5 hits for {q!r}'
    _fmt_row('FTS5 search (2000 frags, 200 q)', samples, f'(index={index_ms:.1f} ms)')
    db.close_all(db_path)


def bench_shelf_sync(tmp_dir):
    lib = tmp_dir / 'library'
    lib.mkdir(parents=True, exist_ok=True)
    # Create 20 small PDF-header files (invalid text ignored after first attempt -> cached in _FAILED)
    # plus 2 valid PDFs so both _SEEN and _STAT_CACHE paths are exercised.
    valid_pdf = _make_multipage_pdf(1)
    for i in range(20):
        p = lib / f'doc-{i:02d}.pdf'
        p.write_bytes(valid_pdf + f'\n% copy {i}\n'.encode())
        old = time.time() - 30
        os.utime(p, (old, old))

    known = set()

    def lookup(digest):
        return digest in known

    def insert(book, _source):
        known.add(book['id'])

    shelf.clear_stat_cache()
    t0 = time.perf_counter()
    shelf.sync(lib, lookup, insert)
    cold_ms = (time.perf_counter() - t0) * 1000.0

    warm_samples = []
    for _ in range(100):
        t1 = time.perf_counter()
        added = shelf.sync(lib, lookup, insert)
        warm_samples.append((time.perf_counter() - t1) * 1000.0)
        assert added == 0

    digest_samples = []
    sample_file = lib / 'doc-00.pdf'
    for _ in range(100):
        t1 = time.perf_counter()
        shelf.digest_of(sample_file)
        digest_samples.append((time.perf_counter() - t1) * 1000.0)

    print(f'{"shelf.sync cold (20 PDFs)":<34} {cold_ms:8.3f} ms')
    _fmt_row('shelf.sync warm (unchanged)', warm_samples)
    _fmt_row('shelf.digest_of stat-cache hit', digest_samples)


def bench_pdf_render(tmp_dir):
    if not shutil.which('pdftoppm'):
        print(f'{"PDF render":<34} SKIPPED (pdftoppm not found)')
        return
    pdf_bytes = _make_multipage_pdf(4)
    cache = books.PageRenderCache(cache_dir=tmp_dir / 'pages', max_memory_pages=16)

    cold_samples = []
    for page in (1, 2):
        t0 = time.perf_counter()
        png = cache.render_page('bench-pdf', lambda: pdf_bytes, page, dpi=1500)
        cold_samples.append((time.perf_counter() - t0) * 1000.0)
        assert png.startswith(b'\x89PNG')

    warm_samples = []
    for i in range(100):
        page = 1 if i % 2 == 0 else 2
        t0 = time.perf_counter()
        png = cache.render_page('bench-pdf', lambda: pdf_bytes, page, dpi=1500)
        warm_samples.append((time.perf_counter() - t0) * 1000.0)
        assert png.startswith(b'\x89PNG')

    # Speculative prefetch for pages 3 & 4
    cache.prefetch_pages('bench-pdf', lambda: pdf_bytes, [3, 4], dpi=1500)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if cache.get_png('bench-pdf', 3, 1500) and cache.get_png('bench-pdf', 4, 1500):
            break
        time.sleep(0.01)

    prefetched_samples = []
    for page in (3, 4) * 20:
        t0 = time.perf_counter()
        png = cache.render_page('bench-pdf', lambda: pdf_bytes, page, dpi=1500)
        prefetched_samples.append((time.perf_counter() - t0) * 1000.0)
        assert png.startswith(b'\x89PNG')

    _fmt_row('PDF render cold (worker/fallback)', cold_samples)
    _fmt_row('PDF render warm (LRU hit)', warm_samples)
    _fmt_row('PDF render prefetched hit', prefetched_samples)

    # E-Ink 4-bit + autocrop byte savings check
    pdf_path = tmp_dir / 'bench-eink.pdf'
    pdf_path.write_bytes(pdf_bytes)
    rgb = books.render_pdf_page(pdf_path, 1, scale_to=1500, fmt='rgb', crop=False)
    eink4 = books.render_pdf_page(pdf_path, 1, scale_to=1500, fmt='eink4', crop=True)
    savings = (1.0 - len(eink4) / max(len(rgb), 1)) * 100.0
    worker_label = 'cpp-worker' if books.PDF_WORKER.available() else 'pdftoppm+pil'
    print(f'{"E-Ink4+crop savings":<34} rgb={len(rgb):7d} B  eink4={len(eink4):7d} B  saved={savings:5.1f}%  ({worker_label})')


def bench_fragment_location(tmp_dir):
    if not shutil.which('pdftotext') or not shutil.which('pdftoppm'):
        print(f'{"/locate (fragment_location)":<34} SKIPPED (poppler tools not found)')
        return
    pdf_bytes = _make_multipage_pdf(4)
    pdf_path = tmp_dir / 'bench-locate.pdf'
    pdf_path.write_bytes(pdf_bytes)
    book_id = 'bench-locate-book'
    fragment = 'sesgo cognitivo y regresion logistica'

    books.DEFAULT_PAGE_CACHE.clear()
    cold_samples = []
    for page in (1, 2):
        t0 = time.perf_counter()
        loc = books.fragment_location(pdf_path, page, fragment, book_id=book_id)
        cold_samples.append((time.perf_counter() - t0) * 1000.0)
        assert loc is not None

    warm_samples = []
    for i in range(100):
        page = 1 if i % 2 == 0 else 2
        t0 = time.perf_counter()
        loc = books.fragment_location(pdf_path, page, fragment, book_id=book_id)
        warm_samples.append((time.perf_counter() - t0) * 1000.0)
        assert loc is not None

    _fmt_row('/locate cold (path, worker/bbox)', cold_samples)
    _fmt_row('/locate warm (cached words+size)', warm_samples)
    books.DEFAULT_PAGE_CACHE.clear()


def bench_http_concurrent_16(tmp_dir):
    import http.client
    import json
    import threading
    import tracemalloc
    from concurrent.futures import ThreadPoolExecutor

    import app

    orig = (app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR)
    app.DATA = tmp_dir / 'http_data'
    app.DB_PATH = app.DATA / 'library.sqlite3'
    app.LIBRARY = tmp_dir / 'http_lib'
    app.MEMORY_DIR = tmp_dir / 'http_mem'
    app.NOTEBOOKS_DIR = tmp_dir / 'http_nbs'
    app.LIBRARY.mkdir(parents=True, exist_ok=True)
    app.initialize()

    pdf_bytes = _make_multipage_pdf(4)
    book = books.extract('stress.pdf', pdf_bytes)
    pdf_file = app.LIBRARY / 'stress.pdf'
    pdf_file.write_bytes(pdf_bytes)
    with app.database() as conn:
        conn.execute(
            'INSERT OR REPLACE INTO books (id, book, pdf, source) VALUES (?, ?, NULL, ?)',
            (book['id'], json.dumps(book), str(pdf_file)),
        )
        db.index_book_fragments(conn, book['id'], book['parts'])

    server = app.ReusableThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
    server.hub_mode = True
    server.run_mode = 'headless'
    server.hub_url = ''
    server.device_id = 'bench-hub'

    class DummyAuth:
        def status(self):
            return {'connected': False}

        def models(self):
            return []

    server.auth = DummyAuth()
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    paths = [
        '/api/status',
        f'/search?q=regresion&book_id={book["id"]}',
        f'/books/{book["id"]}/page/1?format=eink&crop=1&scale=1200',
        '/api/sync/memory?since=0',
    ]
    # Warm up page 1 so concurrent stress reflects steady-state cache + HTTP/1.1 handling
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    conn.request('GET', paths[2])
    conn.getresponse().read()
    conn.close()

    tracemalloc.start()
    errors = []

    def worker(worker_id):
        local_ms = []
        c = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            for i in range(16):
                p = paths[(worker_id + i) % len(paths)]
                t0 = time.perf_counter()
                c.request('GET', p)
                resp = c.getresponse()
                resp.read()
                dt = (time.perf_counter() - t0) * 1000.0
                if resp.status != 200:
                    errors.append((p, resp.status))
                local_ms.append(dt)
        except Exception as exc:
            errors.append(('exc', repr(exc)))
        finally:
            c.close()
        return local_ms

    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            all_lists = list(pool.map(worker, range(16)))
        samples = [ms for sub in all_lists for ms in sub]
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_mb, hwm_mb = _rss_mb()
        _fmt_row(
            'HTTP 16-client stress (256 reqs)',
            samples,
            f'(err={len(errors)} peak_py={peak_bytes / (1024 * 1024):.1f}MB rss={rss_mb:.1f}MB hwm={hwm_mb:.1f}MB)',
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        db.close_all(app.DB_PATH)
        app.DATA, app.DB_PATH, app.LIBRARY, app.MEMORY_DIR, app.NOTEBOOKS_DIR = orig


def bench_narration_prefetch(tmp_dir):
    cache = narration.NarrationCache(tmp_dir / 'narration')
    fake_wav = b'RIFF' + b'\x00' * 16000
    synth_calls = []

    def fake_synth(text):
        time.sleep(0.02)  # simulate 20 ms synthesis latency
        synth_calls.append(text)
        return fake_wav

    positions = [(i, f'Fragmento de prueba {i}.') for i in range(1, 5)]
    cache.prefetch('bench-book', 'bench-voice', positions, fake_synth)

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if all(cache.cached_audio('bench-book', i, 'bench-voice') is not None for i in range(1, 5)):
            break
        time.sleep(0.005)

    hit_samples = []
    for _ in range(25):
        for i in range(1, 5):
            t0 = time.perf_counter()
            audio = cache.clip('bench-book', i, f'Fragmento de prueba {i}.', 'play', 5, 'bench-voice')
            hit_samples.append((time.perf_counter() - t0) * 1000.0)
            assert audio == fake_wav

    _fmt_row('Narration prefetch hit (play)', hit_samples, f'(synth_calls={len(synth_calls)})')
    cache.shutdown(wait=True)


def main():
    print('=== Lumbre Performance Benchmarks ===')
    with tempfile.TemporaryDirectory(prefix='lumbre-bench-') as td:
        tmp_dir = Path(td)
        bench_fts5(tmp_dir)
        bench_shelf_sync(tmp_dir)
        bench_pdf_render(tmp_dir)
        bench_fragment_location(tmp_dir)
        bench_narration_prefetch(tmp_dir)
        bench_http_concurrent_16(tmp_dir)


if __name__ == '__main__':
    main()
