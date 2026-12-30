"""Tests for open-source multi-provider registry, table detection, and normalized word coords."""
import io
import json
import subprocess
import unittest
import zipfile
from unittest.mock import MagicMock, patch

import books
import providers
from providers import (
    GeminiApiProvider,
    LocalCliProvider,
    OpenAICompatProvider,
    build_cli_args,
    get_provider_catalog,
    summarize_table_prompt,
)


class FakeHTTPResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _make_epub_with_html(html_body, title='Libro con tabla'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr(
            'META-INF/container.xml',
            '<container><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>',
        )
        zf.writestr(
            'OEBPS/book.opf',
            f'''<package><metadata><title>{title}</title></metadata>
            <manifest><item id="c1" href="ch1.xhtml"/></manifest>
            <spine><itemref idref="c1"/></spine></package>''',
        )
        zf.writestr('OEBPS/ch1.xhtml', html_body)
    return buf.getvalue()


class GeminiApiProviderTests(unittest.TestCase):
    def test_valid_response_uses_header_not_url(self):
        secret = 'AIzaSySUPERSECRETKEY123456'
        body = json.dumps({
            'candidates': [{
                'content': {
                    'parts': [{'text': 'La tabla muestra crecimiento sostenido.'}],
                },
            }],
        }).encode('utf-8')
        with patch.dict('os.environ', {'GEMINI_API_KEY': f'  {secret}  '}, clear=False), \
             patch('providers.urlopen', return_value=FakeHTTPResponse(body)) as mock_open:
            prov = GeminiApiProvider()
            out = prov.answer('¿Qué muestra?', 'Sección 1: datos', [{'role': 'assistant', 'content': 'Previo'}])
        self.assertEqual(out, 'La tabla muestra crecimiento sostenido.')
        req = mock_open.call_args[0][0]
        self.assertNotIn(secret, req.full_url)
        self.assertNotIn('key=', req.full_url)
        self.assertEqual(req.full_url, 'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent')
        # Request normalizes header casing to capitalize-first.
        header_val = req.get_header('X-goog-api-key')
        self.assertEqual(header_val, secret)
        sent = json.loads(req.data.decode('utf-8'))
        self.assertEqual(sent['contents'][0]['role'], 'model')

    def test_missing_key_raises(self):
        with patch.dict('os.environ', {'GEMINI_API_KEY': ''}, clear=False):
            with self.assertRaises(ValueError):
                GeminiApiProvider().answer('hola', 'texto', [])

    def test_invalid_model_rejected(self):
        with patch.dict('os.environ', {'GEMINI_API_KEY': 'fake'}, clear=False):
            for bad_model in ('../secret', 'gemini 2.5', 'model?key=x', 'a/b'):
                with self.subTest(model=bad_model):
                    with self.assertRaises(ValueError):
                        GeminiApiProvider().answer('hola', 'texto', [], model=bad_model)

    def test_malformed_json_shapes_rejected(self):
        bad_payloads = [
            {'candidates': 'not-a-list'},
            {'candidates': ['not-a-dict']},
            {'candidates': [{'content': 'bad'}]},
            {'candidates': [{'content': {'parts': 'bad'}}]},
            {'candidates': [{'content': {'parts': ['bad']}}]},
            {'candidates': [{'content': {'parts': [{'text': 42}]}}]},
            {'candidates': [{'content': {'parts': [{'text': '   '}]}}]},
            {'candidates': []},
        ]
        with patch.dict('os.environ', {'GEMINI_API_KEY': 'test-key'}, clear=False):
            for payload in bad_payloads:
                raw = json.dumps(payload).encode('utf-8')
                with self.subTest(payload=payload), \
                     patch('providers.urlopen', return_value=FakeHTTPResponse(raw)):
                    with self.assertRaises(ValueError):
                        GeminiApiProvider().answer('hola', 'texto', [])


class OpenAICompatProviderTests(unittest.TestCase):
    def test_url_validation_rejects_bad_schemes(self):
        for bad_url in ('file:///etc/passwd', 'ftp://127.0.0.1:8080', 'javascript:alert(1)', 'not-a-url'):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    OpenAICompatProvider(base_url=bad_url)

    def test_missing_url_raises_on_answer(self):
        with patch.dict('os.environ', {'OPENAI_COMPAT_URL': ''}, clear=False):
            with self.assertRaises(ValueError):
                OpenAICompatProvider().answer('hola', 'texto', [])

    def test_valid_response_without_key(self):
        raw = json.dumps({
            'choices': [{'message': {'content': 'Respuesta desde llama.cpp.'}}],
        }).encode('utf-8')
        with patch('providers.urlopen', return_value=FakeHTTPResponse(raw)) as mock_open:
            prov = OpenAICompatProvider(base_url='http://127.0.0.1:8080', api_key='', default_model='qwen2.5')
            out = prov.answer('hola', 'texto', [])
        self.assertEqual(out, 'Respuesta desde llama.cpp.')
        req = mock_open.call_args[0][0]
        self.assertEqual(req.full_url, 'http://127.0.0.1:8080/v1/chat/completions')
        self.assertIsNone(req.get_header('Authorization'))

    def test_valid_response_with_v1_suffix_and_key(self):
        raw = json.dumps({
            'choices': [{'message': {'content': 'Respuesta remota.'}}],
        }).encode('utf-8')
        with patch('providers.urlopen', return_value=FakeHTTPResponse(raw)) as mock_open:
            prov = OpenAICompatProvider(
                base_url='https://api.example.com/v1',
                api_key='sk-compat-secret',
                default_model='custom-model',
            )
            out = prov.answer('hola', 'texto', [])
        self.assertEqual(out, 'Respuesta remota.')
        req = mock_open.call_args[0][0]
        self.assertEqual(req.full_url, 'https://api.example.com/v1/chat/completions')
        self.assertEqual(req.get_header('Authorization'), 'Bearer sk-compat-secret')


class LocalCliProviderTests(unittest.TestCase):
    def test_build_cli_args_pure(self):
        self.assertEqual(build_cli_args('/usr/bin/mycli', 'hola', mode='stdin'), ['/usr/bin/mycli'])
        self.assertEqual(
            build_cli_args('/usr/bin/mycli', 'hola', mode='print', extra_args=['--quiet']),
            ['/usr/bin/mycli', '--quiet', '--print', 'hola'],
        )
        with self.assertRaises(ValueError):
            build_cli_args('/usr/bin/mycli', 'hola', mode='shell')
        with self.assertRaises(ValueError):
            build_cli_args('/usr/bin/mycli', 'hola', extra_args=['bad\x00arg'])

    def test_missing_binary_error(self):
        with patch('providers.shutil.which', return_value=None):
            with self.assertRaises(ValueError) as ctx:
                LocalCliProvider(command='nonexistent-cli').answer('hola', 'texto', [])
        self.assertIn('nonexistent-cli', str(ctx.exception))

    def test_valid_response_uses_shell_false(self):
        fake_proc = MagicMock(returncode=0, stdout=b'Respuesta CLI.\n', stderr=b'')
        with patch('providers.shutil.which', return_value='/usr/bin/gemini'), \
             patch('providers.subprocess.run', return_value=fake_proc) as mock_run:
            out = LocalCliProvider(command='gemini', mode='stdin', timeout=15).answer('¿Qué dice?', 'ctx', [])
        self.assertEqual(out, 'Respuesta CLI.')
        kwargs = mock_run.call_args.kwargs
        self.assertIs(kwargs['shell'], False)
        self.assertEqual(kwargs['timeout'], 15)
        self.assertIsNotNone(kwargs['input'])

    def test_timeout_and_nonzero_exit_errors(self):
        with patch('providers.shutil.which', return_value='/usr/bin/agy'), \
             patch('providers.subprocess.run', side_effect=subprocess.TimeoutExpired(cmd=['agy'], timeout=5)):
            with self.assertRaises(ValueError) as ctx:
                LocalCliProvider(command='agy', timeout=5).answer('hola', 'texto', [])
        self.assertIn('tardó demasiado', str(ctx.exception))

        fail_proc = MagicMock(returncode=2, stdout=b'', stderr=b'boom')
        with patch('providers.shutil.which', return_value='/usr/bin/agy'), \
             patch('providers.subprocess.run', return_value=fail_proc):
            with self.assertRaises(ValueError) as ctx:
                LocalCliProvider(command='agy').answer('hola', 'texto', [])
        self.assertIn('código 2', str(ctx.exception))

    def test_oversized_stdout_rejected(self):
        big_proc = MagicMock(returncode=0, stdout=b'x' * (providers.MAX_CLI_OUTPUT_BYTES + 1), stderr=b'')
        with patch('providers.shutil.which', return_value='/usr/bin/agy'), \
             patch('providers.subprocess.run', return_value=big_proc):
            with self.assertRaises(ValueError):
                LocalCliProvider(command='agy').answer('hola', 'texto', [])


class CatalogAndPromptTests(unittest.TestCase):
    def test_catalog_never_exposes_secrets(self):
        secret_openai = 'sk-proj-TOPSECRET-999'
        secret_gemini = 'AIzaSy-TOPSECRET-888'
        secret_compat = 'compat-TOPSECRET-777'
        fake_env = {
            'OPENAI_API_KEY': secret_openai,
            'GEMINI_API_KEY': secret_gemini,
            'OPENAI_COMPAT_URL': 'http://127.0.0.1:1234',
            'OPENAI_COMPAT_KEY': secret_compat,
            'LECTOR_OLLAMA_URL': 'http://127.0.0.1:11434',
            'LECTOR_CLI_COMMAND': '',
        }
        catalog = get_provider_catalog(env=fake_env)
        serialized = json.dumps(catalog)
        self.assertNotIn(secret_openai, serialized)
        self.assertNotIn(secret_gemini, serialized)
        self.assertNotIn(secret_compat, serialized)
        by_id = {entry['id']: entry for entry in catalog}
        self.assertTrue(by_id['mock']['configured'])
        self.assertTrue(by_id['ollama']['configured'])
        self.assertTrue(by_id['openai_compat']['configured'])
        self.assertTrue(by_id['openai']['configured'])
        self.assertTrue(by_id['gemini']['configured'])
        self.assertFalse(by_id['local_cli']['configured'])
        for entry in catalog:
            self.assertEqual(
                set(entry.keys()),
                {'id', 'label', 'kind', 'env_vars', 'configured', 'models'},
            )

    def test_summarize_table_prompt_in_spanish(self):
        prompt = summarize_table_prompt('Año | Ventas\n2024 | 100\n2025 | 150', context_text='Resultados anuales.')
        self.assertIn('2 a 4 frases', prompt)
        self.assertIn('Resultados anuales.', prompt)
        self.assertIn('Año | Ventas', prompt)


class TableDetectionAndWordsTests(unittest.TestCase):
    def test_epub_heading_and_table_detection(self):
        xhtml = '''<html><body>
            <h1>Capítulo 1</h1>
            <p>Introducción al tema.</p>
            <table>
                <thead><tr><th>Año</th><th>Valor</th></tr></thead>
                <tbody>
                    <tr><td>2024</td><td>10</td></tr>
                    <tr><td>2025</td><td>25</td></tr>
                </tbody>
            </table>
            <h2>Resumen</h2>
            <p>Conclusión breve.</p>
        </body></html>'''
        book = books.extract('tabla.epub', _make_epub_with_html(xhtml))
        parts = book['parts']
        self.assertEqual(parts[0], {'page': 1, 'text': 'Capítulo 1', 'heading': True})
        self.assertEqual(parts[1], {'page': 1, 'text': 'Introducción al tema.'})
        self.assertEqual(parts[2]['block_type'], 'table')
        self.assertEqual(parts[2]['page'], 1)
        self.assertEqual(parts[2]['text'], 'Año | Valor\n2024 | 10\n2025 | 25')
        self.assertEqual(parts[3], {'page': 1, 'text': 'Resumen', 'heading': True})
        self.assertEqual(parts[4], {'page': 1, 'text': 'Conclusión breve.'})

    def test_pdf_table_detection_preserves_prose(self):
        sections = [
            'Párrafo normal uno. Segunda oración.\n\n'
            'Tabla 1: Comparación trimestral\n'
            'Q1   120   15%\n'
            'Q2   180   22%\n\n'
            'Mes    Ingresos   Costos\n'
            'Ene    100        60\n'
            'Feb    120        70\n'
            'Mar    140        75'
        ]
        parts = books.fragments(sections, visual_pages=True)
        prose = [p for p in parts if 'block_type' not in p]
        tables = [p for p in parts if p.get('block_type') == 'table']
        self.assertEqual([p['text'] for p in prose], ['Párrafo normal uno.', 'Segunda oración.'])
        self.assertEqual(len(tables), 2)
        self.assertIn('Tabla 1', tables[0]['text'])
        self.assertIn('Ene | 100 | 60', tables[1]['text'])

    def test_page_words_normalized_coordinates_and_lines(self):
        cached = {
            'width': 500.0,
            'height': 1000.0,
            'words': [
                {'xMin': 200.0, 'yMin': 100.0, 'xMax': 250.0, 'yMax': 120.0, 'text': 'mundo'},
                {'xMin': 50.0, 'yMin': 100.0, 'xMax': 100.0, 'yMax': 120.0, 'text': 'Hola'},
                {'xMin': 50.0, 'yMin': 200.0, 'xMax': 150.0, 'yMax': 220.0, 'text': 'Línea2'},
            ],
        }
        with patch('books.page_words', return_value=cached):
            out = books.page_words_normalized(b'%PDF-1.4', 1, book_id='test-book')
        self.assertEqual(out['page'], 1)
        self.assertEqual(out['width'], 500.0)
        self.assertEqual(out['height'], 1000.0)
        words = out['words']
        self.assertEqual([w['text'] for w in words], ['Hola', 'mundo', 'Línea2'])
        self.assertEqual([w['line'] for w in words], [0, 0, 1])
        self.assertAlmostEqual(words[0]['x'], 0.1)
        self.assertAlmostEqual(words[0]['y'], 0.1)
        self.assertAlmostEqual(words[0]['w'], 0.1)
        self.assertAlmostEqual(words[0]['h'], 0.02)
        self.assertAlmostEqual(words[2]['y'], 0.2)
        self.assertAlmostEqual(words[2]['w'], 0.2)


if __name__ == '__main__':
    unittest.main()
