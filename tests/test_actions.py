"""Unit tests for offline action routing, validation, and LLM response parsing."""
import json
import time
import unittest

import actions


SAMPLE_BOOK = {
    'id': 'a' * 64,
    'title': 'Sesgos y decisiones',
    'kind': 'pdf',
    'pages': 20,
    'parts': [
        {'page': 1, 'text': 'Introducción al pensamiento rápido y lento.'},
        {'page': 3, 'text': 'El sesgo de anclaje influye en nuestras estimaciones.'},
        {'page': 12, 'text': 'Conclusión sobre la probabilidad bayesiana.'},
    ],
}

SAMPLE_CATALOG = [
    {'id': 'a' * 64, 'title': 'Sesgos y decisiones', 'kind': 'pdf'},
    {'id': 'b' * 64, 'title': 'Introducción a la física cuántica', 'kind': 'epub'},
    {'id': 'c' * 64, 'title': 'Cálculo diferencial', 'kind': 'pdf'},
]

SAMPLE_TOC = [
    {'title': 'Introducción', 'page': 1, 'level': 0},
    {'title': 'Sesgos cognitivos', 'page': 3, 'level': 0},
    {'title': 'Probabilidad', 'page': 12, 'level': 0},
]


class ActionRouterTests(unittest.TestCase):
    def test_go_to_page_variants_and_bounds(self):
        for phrase in ('Andá a la página 12', 'Página 12', 'Ir a pág. 12', 'Mostrame la hoja 12'):
            acts, answer = actions.parse_local_command(phrase, book=SAMPLE_BOOK, position=0)
            self.assertEqual(acts, [{'type': 'go_to_page', 'page': 12}], msg=phrase)
            self.assertIn('12', answer)

        # Out-of-range page returns empty action list with helpful message.
        acts, answer = actions.parse_local_command('Página 99', book=SAMPLE_BOOK, position=0)
        self.assertEqual(acts, [])
        self.assertIn('rango', answer.lower())

    def test_open_book_fuzzy_match_and_ambiguity(self):
        acts, answer = actions.parse_local_command(
            'Abrí el PDF de fisica cuantica',
            book=SAMPLE_BOOK,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(acts, [{
            'type': 'open_book',
            'book_id': 'b' * 64,
            'title': 'Introducción a la física cuántica',
        }])
        self.assertIn('física cuántica', answer)

        # Exact-ish match ignoring accents/filler words
        acts, _ = actions.parse_local_command(
            'Abrime calculo',
            book=SAMPLE_BOOK,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(acts[0]['book_id'], 'c' * 64)

        # Missing book
        acts, answer = actions.parse_local_command(
            'Abrí el libro de astrología medieval',
            book=SAMPLE_BOOK,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(acts, [])
        self.assertIn('No encontré', answer)

        # Ambiguous match between two very similar titles
        ambiguous_catalog = [
            {'id': '1' * 64, 'title': 'Algebra Lineal Uno', 'kind': 'pdf'},
            {'id': '2' * 64, 'title': 'Algebra Lineal Dos', 'kind': 'pdf'},
        ]
        acts, answer = actions.parse_local_command(
            'Abrí algebra lineal',
            catalog=ambiguous_catalog,
        )
        self.assertEqual(acts, [])
        self.assertIn('varios libros', answer.lower())

    def test_chapter_navigation_with_toc(self):
        acts, answer = actions.parse_local_command(
            'Siguiente capítulo',
            book=SAMPLE_BOOK,
            position=0,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [{'type': 'go_to_page', 'page': 3}])
        self.assertIn('Sesgos cognitivos', answer)

        acts, answer = actions.parse_local_command(
            'Capítulo anterior',
            book=SAMPLE_BOOK,
            position=2,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [{'type': 'go_to_page', 'page': 3}])
        self.assertIn('Sesgos cognitivos', answer)

    def test_highlight_and_note_commands(self):
        acts, answer = actions.parse_local_command(
            'Subrayá este párrafo en cian: concepto clave',
            book=SAMPLE_BOOK,
            position=1,
        )
        self.assertEqual(acts, [{
            'type': 'highlight',
            'fragment_idx': 1,
            'page': 3,
            'quote': SAMPLE_BOOK['parts'][1]['text'],
            'note': 'concepto clave',
            'color': 'cyan',
        }])
        self.assertIn('cian', answer.lower())

        acts, _ = actions.parse_local_command(
            'Resaltá esto en rosa',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual(acts[0]['type'], 'highlight')
        self.assertEqual(acts[0]['color'], 'pink')

        acts, _ = actions.parse_local_command(
            'Anotá: revisar este ejemplo en amarillo',
            book=SAMPLE_BOOK,
            position=2,
        )
        self.assertEqual(acts[0]['type'], 'highlight')
        self.assertEqual(acts[0]['color'], 'yellow')
        self.assertEqual(acts[0]['note'], 'revisar este ejemplo')
        self.assertEqual(acts[0]['page'], 12)

    def test_bookmark_and_search_commands(self):
        acts, _ = actions.parse_local_command('Guardá marcador repaso final', book=SAMPLE_BOOK, position=1)
        self.assertEqual(acts, [{
            'type': 'bookmark',
            'fragment_idx': 1,
            'page': 3,
            'label': 'repaso final',
        }])

        acts, _ = actions.parse_local_command('Poné un marcador', book=SAMPLE_BOOK, position=0)
        self.assertEqual(acts[0]['type'], 'bookmark')
        self.assertEqual(acts[0]['label'], 'Página 1')

        acts, _ = actions.parse_local_command('Buscá sesgo de anclaje', book=SAMPLE_BOOK, position=0)
        self.assertEqual(acts, [{'type': 'search', 'query': 'sesgo de anclaje'}])

    def test_speed_and_playback_commands(self):
        acts, _ = actions.parse_local_command('Velocidad 1.5', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 1.5}])

        acts, _ = actions.parse_local_command('Poné la velocidad en 1,25×', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 1.25}])

        # Clamping bounds 0.5..2.5
        acts, _ = actions.parse_local_command('Velocidad 9.0', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 2.5}])
        acts, _ = actions.parse_local_command('Velocidad 0.1', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 0.5}])

        acts, _ = actions.parse_local_command('Más rápido', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 1.25}])
        acts, _ = actions.parse_local_command('Más lento', current_speed=1.0)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 0.75}])
        acts, _ = actions.parse_local_command('Velocidad normal', current_speed=1.75)
        self.assertEqual(acts, [{'type': 'set_speed', 'rate': 1.0}])

        for phrase, expected in (
            ('Pausá', 'pause'),
            ('Reproducí', 'play'),
            ('Siguiente', 'next'),
            ('Anterior', 'prev'),
        ):
            acts, _ = actions.parse_local_command(phrase)
            self.assertEqual(acts, [{'type': 'playback', 'command': expected}], msg=phrase)

    def test_normal_question_falls_through_to_llm(self):
        acts, answer = actions.parse_local_command(
            '¿Por qué el sesgo de anclaje afecta las negociaciones?',
            book=SAMPLE_BOOK,
            position=1,
            catalog=SAMPLE_CATALOG,
        )
        self.assertIsNone(acts)
        self.assertIsNone(answer)

    def test_validate_actions_and_extract_llm_response(self):
        payload = {
            'answer': 'Te llevo a la página 12 y ajusto la velocidad.',
            'actions': [
                {'type': 'go_to_page', 'page': 12},
                {'type': 'go_to_page', 'page': 999},  # out of range -> dropped
                {'type': 'set_speed', 'rate': 5.0},   # clamped to 2.5
                {'type': 'playback', 'command': 'PAUSE'},
                {'type': 'unknown_op', 'foo': 'bar'}, # invalid -> dropped
                {'type': 'open_book', 'title': 'fisica cuantica'},
                {'type': 'highlight', 'fragment_idx': 1, 'color': 'verde', 'note': 'ojo'},
                {'type': 'search', 'query': 'sesgo'},
            ],
        }
        answer, validated = actions.extract_llm_response(
            '```json\n' + json.dumps(payload, ensure_ascii=False) + '\n```',
            book=SAMPLE_BOOK,
            position=0,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(answer, payload['answer'])
        self.assertEqual([a['type'] for a in validated], [
            'go_to_page', 'set_speed', 'playback', 'open_book', 'highlight', 'search',
        ])
        self.assertEqual(validated[1]['rate'], 2.5)
        self.assertEqual(validated[2]['command'], 'pause')
        self.assertEqual(validated[3]['book_id'], 'b' * 64)
        self.assertEqual(validated[4]['color'], 'green')

        # Plain text fallback
        plain_ans, plain_acts = actions.extract_llm_response('Respuesta directa sin JSON.')
        self.assertEqual(plain_ans, 'Respuesta directa sin JSON.')
        self.assertEqual(plain_acts, [])

    def test_local_router_latency_under_5ms(self):
        samples = [
            'Página 12',
            'Abrí el PDF de fisica cuantica',
            'Subrayá este párrafo en cian',
            'Guardá marcador clave',
            'Buscá sesgo',
            'Velocidad 1.5',
            'Pausá',
        ]
        t0 = time.perf_counter()
        for _ in range(50):
            for phrase in samples:
                actions.parse_local_command(
                    phrase,
                    book=SAMPLE_BOOK,
                    position=1,
                    catalog=SAMPLE_CATALOG,
                    toc=SAMPLE_TOC,
                )
        elapsed_ms = (time.perf_counter() - t0) * 1000 / (50 * len(samples))
        self.assertLess(elapsed_ms, 5.0, f'Local router took {elapsed_ms:.3f} ms/cmd')

    def test_compound_command_with_ordinal_and_note(self):
        book = {
            'id': 'c' * 64,
            'title': 'Demo',
            'kind': 'pdf',
            'pages': 10,
            'parts': [
                {'page': 1, 'text': 'Intro.'},
                {'page': 5, 'text': 'Primer párrafo de la página cinco.'},
                {'page': 5, 'text': 'Segundo párrafo clave de la página cinco.'},
            ],
        }
        acts, ans = actions.parse_local_command(
            'andá a la página 5 y subrayá el segundo párrafo en cian con nota: clave',
            book=book,
            position=0,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[0], {'type': 'go_to_page', 'page': 5})
        self.assertEqual(acts[1]['type'], 'highlight')
        self.assertEqual(acts[1]['fragment_idx'], 2)
        self.assertEqual(acts[1]['page'], 5)
        self.assertEqual(acts[1]['color'], 'cyan')
        self.assertEqual(acts[1]['note'], 'clave')
        self.assertIn('página 5', ans.lower())

    def test_compound_command_preserves_connectors_in_notes_quotes_and_search(self):
        acts, _ = actions.parse_local_command(
            'andá a la página 3 y anotá: causa y efecto',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[0], {'type': 'go_to_page', 'page': 3})
        self.assertEqual(acts[1]['type'], 'highlight')
        self.assertEqual(acts[1]['page'], 3)
        self.assertEqual(acts[1]['note'], 'causa y efecto')

        acts, _ = actions.parse_local_command(
            'andá a la página 3 y anotá: causa y efecto; pausá',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual([a['type'] for a in acts], ['go_to_page', 'highlight', 'playback'])
        self.assertEqual(acts[1]['note'], 'causa y efecto')
        self.assertEqual(acts[2]['command'], 'pause')

        acts, _ = actions.parse_local_command(
            'andá a la página 3 y buscá "causa y efecto" y pausá',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual(acts, [
            {'type': 'go_to_page', 'page': 3},
            {'type': 'search', 'query': 'causa y efecto'},
            {'type': 'playback', 'command': 'pause'},
        ])

        acts, _ = actions.parse_local_command(
            'andá a la página 3 y buscá sesgo y anclaje',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual(acts, [
            {'type': 'go_to_page', 'page': 3},
            {'type': 'search', 'query': 'sesgo y anclaje'},
        ])

        acts, _ = actions.parse_local_command(
            'andá a la página 3 y buscá guerra y paz y pausá',
            book=SAMPLE_BOOK,
            position=0,
        )
        self.assertEqual(acts, [
            {'type': 'go_to_page', 'page': 3},
            {'type': 'search', 'query': 'guerra y paz'},
            {'type': 'playback', 'command': 'pause'},
        ])

    def test_compound_open_book_resets_virtual_state_and_bounds(self):
        # Old SAMPLE_BOOK has pages=20; after open_book, page 25 must NOT be rejected.
        acts, _ = actions.parse_local_command(
            'abrí fisica cuantica y andá a la página 25',
            book=SAMPLE_BOOK,
            position=2,
            catalog=SAMPLE_CATALOG,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [
            {'type': 'open_book', 'book_id': 'b' * 64, 'title': 'Introducción a la física cuántica'},
            {'type': 'go_to_page', 'page': 25},
        ])

        # Subsequent note/highlight must not leak old book's fragment_idx or quote.
        acts, _ = actions.parse_local_command(
            'abrí fisica cuantica y anotá: empezar de cero',
            book=SAMPLE_BOOK,
            position=2,
            catalog=SAMPLE_CATALOG,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[0]['type'], 'open_book')
        self.assertEqual(acts[1]['type'], 'highlight')
        self.assertEqual(acts[1]['fragment_idx'], 0)
        self.assertEqual(acts[1]['page'], 1)
        self.assertEqual(acts[1]['quote'], '')
        self.assertEqual(acts[1]['note'], 'empezar de cero')

        # Old book's toc must not affect chapter navigation after open_book.
        acts, ans = actions.parse_local_command(
            'abrí fisica cuantica y siguiente capítulo',
            book=SAMPLE_BOOK,
            position=0,
            catalog=SAMPLE_CATALOG,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [
            {'type': 'open_book', 'book_id': 'b' * 64, 'title': 'Introducción a la física cuántica'},
        ])
        self.assertIn('último capítulo', ans.lower())

    def test_go_to_chapter_by_number_and_title(self):
        acts, answer = actions.parse_local_command(
            'ir al capítulo 2',
            book=SAMPLE_BOOK,
            position=0,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [{'type': 'go_to_page', 'page': 3}])
        self.assertIn('Sesgos cognitivos', answer)

        acts, answer = actions.parse_local_command(
            'capítulo 3',
            book=SAMPLE_BOOK,
            position=0,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [{'type': 'go_to_page', 'page': 12}])
        self.assertIn('Probabilidad', answer)

        acts, answer = actions.parse_local_command(
            'ir al capítulo probabilidad',
            book=SAMPLE_BOOK,
            position=0,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [{'type': 'go_to_page', 'page': 12}])
        self.assertIn('Probabilidad', answer)

        acts, answer = actions.parse_local_command(
            'ir al capítulo 99',
            book=SAMPLE_BOOK,
            position=0,
            toc=SAMPLE_TOC,
        )
        self.assertEqual(acts, [])
        self.assertIn('rango', answer.lower())

        acts, answer = actions.parse_local_command(
            'ir al capítulo 2',
            book=SAMPLE_BOOK,
            position=0,
            toc=None,
        )
        self.assertEqual(acts, [])
        self.assertIn('índice', answer.lower())

    def test_multi_device_and_undo_commands(self):
        acts, _ = actions.parse_local_command(
            'mandale este libro a la tablet',
            book=SAMPLE_BOOK,
            position=0,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(acts[0]['type'], 'send_to_device')
        self.assertEqual(acts[0]['target'], 'tablet')

        acts, _ = actions.parse_local_command(
            'pasale fisica cuantica al kindle',
            book=SAMPLE_BOOK,
            position=0,
            catalog=SAMPLE_CATALOG,
        )
        self.assertEqual(acts[0]['type'], 'send_to_device')
        self.assertEqual(acts[0]['target'], 'kindle')
        self.assertEqual(acts[0]['book_id'], 'b' * 64)

        acts, _ = actions.parse_local_command('sincronizá los dispositivos')
        self.assertEqual(acts, [{'type': 'sync_devices'}])

        acts, _ = actions.parse_local_command('deshacé la última acción')
        self.assertEqual(acts, [{'type': 'undo_last_action'}])

    def test_study_intent_flows_to_llm_and_ollama_provider(self):
        intent = actions.extract_study_intent(
            'traé mis subrayados de fisica cuantica y armame un debate difícil',
            SAMPLE_CATALOG,
        )
        self.assertIsNotNone(intent)
        self.assertEqual(intent['book']['id'], 'b' * 64)
        acts, ans = actions.parse_local_command(
            'traé mis subrayados de fisica cuantica y armame un debate difícil',
            book=SAMPLE_BOOK,
            catalog=SAMPLE_CATALOG,
        )
        self.assertIsNone(acts)
        self.assertIsNone(ans)

        # Verify OllamaProvider talks cleanly to a mock HTTP endpoint
        import io
        from unittest.mock import patch
        from providers import OllamaProvider

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with patch('providers.urlopen', return_value=FakeResp(b'{"message": {"content": "Respuesta local"}}')) as mock_open:
            prov = OllamaProvider(base_url='http://127.0.0.1:11434', default_model='llama3.2')
            out = prov.answer('¿Qué dice?', 'Pág. 1: Texto.', [])
            self.assertEqual(out, 'Respuesta local')
            req = mock_open.call_args[0][0]
            self.assertEqual(req.full_url, 'http://127.0.0.1:11434/api/chat')

    def test_validate_actions_guards_unhashable_fields(self):
        malformed = [
            {'type': ['go_to_page'], 'page': 2},
            {'type': {'nested': 'playback'}, 'command': 'pause'},
            {'type': 'open_book', 'book_id': ['not-hashable'], 'title': ''},
            {'type': 'open_book', 'book_id': {'id': 'x'}, 'title': 'fisica cuantica'},
            {'type': 'go_to_page', 'page': 5},
        ]
        validated = actions.validate_actions(malformed, book=SAMPLE_BOOK, position=0, catalog=SAMPLE_CATALOG)
        self.assertEqual(validated, [
            {'type': 'open_book', 'book_id': 'b' * 64, 'title': 'Introducción a la física cuántica'},
            {'type': 'go_to_page', 'page': 5},
        ])


if __name__ == '__main__':
    unittest.main()
