import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import app
import lookup


class _FakeResponse:
    def __init__(self, body, status=200):
        self._buf = io.BytesIO(body if isinstance(body, bytes) else body.encode('utf-8'))
        self.status = status

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._buf.close()
        return False


class LookupUnitTests(unittest.TestCase):
    def test_normalize_term(self):
        self.assertEqual(lookup.normalize_term('  «Café!»  '), 'cafe')
        self.assertEqual(lookup.normalize_term('—Árboles;'), 'arboles')
        self.assertEqual(lookup.normalize_term(''), '')

    def test_define_local_formats_accents_and_plurals(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / 'dict_a.json').write_text(
                json.dumps({'Entropía': 'Medida del desorden en un sistema.'}, ensure_ascii=False),
                encoding='utf-8',
            )
            (d / 'dict_b.json').write_text(
                json.dumps([{'term': 'Árbol', 'definition': 'Planta perenne de tallo leñoso.'}], ensure_ascii=False),
                encoding='utf-8',
            )
            (d / 'dict_c.tsv').write_text(
                '# comentario\n\nAlgoritmo\tSecuencia finita de pasos.\n',
                encoding='utf-8',
            )

            # JSON dict, accent/case insensitive
            hit = lookup.define_local('«entropia»', d)
            self.assertTrue(hit['found'])
            self.assertEqual(hit['term'], 'Entropía')
            self.assertEqual(hit['source'], 'dict_a.json')

            # JSON list + plural fallback (-es)
            hit_plural = lookup.define_local('arboles', d)
            self.assertTrue(hit_plural['found'])
            self.assertEqual(hit_plural['term'], 'Árbol')
            self.assertEqual(hit_plural['source'], 'dict_b.json')

            # TSV + plural fallback (-s)
            hit_tsv = lookup.define_local('algoritmos', d)
            self.assertTrue(hit_tsv['found'])
            self.assertEqual(hit_tsv['term'], 'Algoritmo')
            self.assertEqual(hit_tsv['source'], 'dict_c.tsv')

            # Miss with hint
            miss = lookup.define_local('inexistente', d)
            self.assertFalse(miss['found'])
            self.assertEqual(miss['term'], 'inexistente')
            self.assertIn('dictionaries/', miss['hint'])

    def test_lookup_wikipedia_es_hit(self):
        payload = json.dumps({
            'title': 'Entropía',
            'extract': 'Magnitud física termodinámica.',
            'content_urls': {'desktop': {'page': 'https://es.wikipedia.org/wiki/Entrop%C3%ADa'}},
        })
        with patch('lookup.urlopen', return_value=_FakeResponse(payload)) as mock_open:
            res = lookup.lookup_wikipedia('Entropía')
        self.assertTrue(res['found'])
        self.assertEqual(res['lang'], 'es')
        self.assertEqual(res['title'], 'Entropía')
        self.assertIn('termodinámica', res['extract'])
        self.assertEqual(res['url'], 'https://es.wikipedia.org/wiki/Entrop%C3%ADa')
        self.assertIn('es.wikipedia.org', mock_open.call_args[0][0].full_url)

    def test_lookup_wikipedia_en_fallback_on_404(self):
        payload = json.dumps({
            'title': 'Entropy',
            'extract': 'Scientific concept measuring disorder.',
            'content_urls': {'desktop': {'page': 'https://en.wikipedia.org/wiki/Entropy'}},
        })

        def fake_urlopen(req, timeout=6):
            if 'es.wikipedia.org' in req.full_url:
                raise HTTPError(req.full_url, 404, 'Not Found', hdrs=None, fp=None)
            return _FakeResponse(payload)

        with patch('lookup.urlopen', side_effect=fake_urlopen):
            res = lookup.lookup_wikipedia('Entropy')
        self.assertTrue(res['found'])
        self.assertEqual(res['lang'], 'en')
        self.assertEqual(res['title'], 'Entropy')

    def test_lookup_wikipedia_both_404_with_hint(self):
        def fake_urlopen(req, timeout=6):
            raise HTTPError(req.full_url, 404, 'Not Found', hdrs=None, fp=None)

        with patch('lookup.urlopen', side_effect=fake_urlopen):
            res = lookup.lookup_wikipedia('termino_que_no_existe_xyz')
        self.assertFalse(res['found'])
        self.assertIn('🤖 Wiki', res['hint'])

    def test_build_selection_prompt_presets_and_validation(self):
        for mode in ('translate', 'simple', 'deep', 'wiki'):
            prompt = lookup.build_selection_prompt(mode, 'La entropía aumenta.')
            self.assertIn('La entropía aumenta.', prompt)
        wiki_prompt = lookup.build_selection_prompt('wiki', 'Entropía')
        for heading in ('Definición', 'Origen / Contexto', 'Puntos clave', 'Relación con la lectura', 'Véase también'):
            self.assertIn(heading, wiki_prompt)
        with self.assertRaises(ValueError):
            lookup.build_selection_prompt('unknown', 'texto')
        with self.assertRaises(ValueError):
            lookup.build_selection_prompt('translate', '   ')


class LookupHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dict_dir = Path(self.tmp.name) / 'dictionaries'
        self.dict_dir.mkdir()
        (self.dict_dir / 'glosario.json').write_text(
            json.dumps({'Heurística': 'Atajo mental para resolver problemas.'}, ensure_ascii=False),
            encoding='utf-8',
        )
        self.env_patch = patch.dict('os.environ', {'LECTOR_DICTIONARIES': str(self.dict_dir)})
        self.env_patch.start()
        self.server = app.ReusableThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_get_lookup_define(self):
        with urlopen(f'http://127.0.0.1:{self.port}/lookup/define?q=heuristica', timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(data['found'])
        self.assertEqual(data['term'], 'Heurística')
        self.assertEqual(data['source'], 'glosario.json')

    def test_get_lookup_wiki(self):
        fake = {'found': True, 'title': 'Heurística', 'lang': 'es', 'extract': 'Estrategia práctica.', 'url': 'https://es.wikipedia.org/wiki/Heur%C3%ADstica'}
        with patch('app.lookup_mod.lookup_wikipedia', return_value=fake) as mock_wiki:
            with urlopen(f'http://127.0.0.1:{self.port}/lookup/wiki?q=heuristica', timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode('utf-8'))
        mock_wiki.assert_called_once_with('heuristica')
        self.assertEqual(data, fake)


if __name__ == '__main__':
    unittest.main()
