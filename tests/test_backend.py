import base64
import hashlib
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
import unittest
from urllib.parse import parse_qs, urlsplit

from books import extract
from chatgpt import ChatGPTProvider, completed_text
from fixtures import epub, pdf
from providers import MockProvider, context
from voice import can_listen, speak, transcribe


class ReaderTests(unittest.TestCase):
    def test_epub_order_and_extracted_context(self):
        book = extract('prueba.epub', epub())
        self.assertEqual([p['text'] for p in book['parts']], ['Primer capítulo.', 'Otra frase.', 'Segundo capítulo.'])
        excerpt = context(book, 1, '¿Qué dice el primer capítulo?')
        self.assertIn('Sección 1: Primer capítulo.', excerpt)
        self.assertIn('Primer capítulo.', MockProvider().answer('primer capítulo', excerpt, []))

    @unittest.skipUnless(shutil.which('pdftotext') and shutil.which('pdftoppm'), 'Poppler requerido')
    def test_pdf_extraction_and_rendering(self):
        book = extract('prueba.pdf', pdf())
        self.assertEqual(book['parts'][1], dict(text='La segunda frase.', page=1))
        image = subprocess.check_output(['pdftoppm', '-singlefile', '-png', '-'], input=pdf())
        self.assertTrue(image.startswith(b'\x89PNG'))

    @unittest.skipUnless(shutil.which('espeak-ng'), 'eSpeak NG requerido')
    @patch.dict('os.environ', {'LECTOR_PIPER_MODEL': ''})
    def test_real_spanish_wav(self):
        pcm = speak('La regresión logística estima una probabilidad.')
        self.assertEqual(pcm[:4], b'RIFF')
        self.assertGreater(len(pcm), 16000)

    @unittest.skipUnless(shutil.which('espeak-ng') and can_listen(), 'Vosk y eSpeak NG requeridos')
    @patch.dict('os.environ', {'LECTOR_PIPER_MODEL': ''})
    def test_spanish_audio_decoding(self):
        pcm = speak('Hola buenos días. Una pregunta sobre el libro.')
        recording = subprocess.check_output(['ffmpeg', '-loglevel', 'error', '-i', 'pipe:0',
                                             '-c:a', 'libopus', '-f', 'webm', 'pipe:1'], input=pcm)
        self.assertTrue({'pregunta', 'libro', 'hola'} & set(transcribe(recording).split()))

    def test_chatgpt_requires_completed_stream(self):
        delta = b'data: {"type":"response.output_text.delta","delta":"Hola"}\n'
        self.assertEqual(completed_text([delta, b'data: {"type":"response.completed"}\n']), 'Hola')
        with self.assertRaises(ValueError):
            completed_text([delta])

    def test_chatgpt_oauth_start_parameters(self):
        import importlib.util
        if not importlib.util.find_spec('jwt'):
            self.skipTest('PyJWT requerido')
        with tempfile.TemporaryDirectory() as directory:
            provider = ChatGPTProvider(directory)
            uri = 'http://127.0.0.1:8765/auth/callback'
            url = urlsplit(provider.start(uri))
            args = parse_qs(url.query)
            verifier = provider.pending[3]
            expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            self.assertEqual(args['code_challenge'], [expected])
            self.assertEqual(args['redirect_uri'], [uri])
            self.assertEqual(url.hostname, 'auth.openai.com')
            with self.assertRaises(ValueError):
                provider.finish('state=wrong&code=example', uri)

    def test_signed_chatgpt_callback_and_protected_storage(self):
        try:
            import jwt
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest('PyJWT con crypto requerido')
        with tempfile.TemporaryDirectory() as directory:
            provider = ChatGPTProvider(directory)
            uri = 'http://127.0.0.1:8765/auth/callback'
            params = parse_qs(urlsplit(provider.start(uri)).query)
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            token = jwt.encode(dict(iss='https://auth.openai.com', aud='oaiapp_test', sub='user_test',
                                    exp=int(time.time()) + 90, nonce=params['nonce'][0]), key, algorithm='RS256')
            response = dict(id_token=token, access_token='a', refresh_token='r', expires_in=3600,
                            scope='resource.invoke chatgpt.tokens.use.direct')
            with (patch('chatgpt.token_request', return_value=response) as exchange,
                  patch('chatgpt.metadata', return_value={'jwks_uri': 'https://auth.openai.com/jwks'}),
                  patch('jwt.PyJWKClient') as jwks):
                jwks.return_value.get_signing_key_from_jwt.return_value.key = key.public_key()
                query = f"state={params['state'][0]}&code=fake&client_id=oaiapp_test"
                self.assertIn('Cuenta conectada', provider.finish(query, uri))
                self.assertEqual(exchange.call_args.kwargs['redirect_uri'], uri)
            self.assertTrue(provider.status()['connected'])
            self.assertEqual((Path(directory) / 'chatgpt.json').stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
