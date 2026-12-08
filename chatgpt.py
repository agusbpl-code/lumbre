"""Official public-client OAuth flow for locally hosted open-source apps."""
import base64
import hashlib
import importlib.util
import json
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from threading import RLock
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from providers import API, INSTRUCTIONS

ISSUER = 'https://auth.openai.com'
TOKEN = ISSUER + '/api/accounts/oauth/token'
SCOPES = 'openid profile email offline_access resource.invoke chatgpt.tokens.use.direct'
REQUIRED = {'resource.invoke', 'chatgpt.tokens.use.direct'}
CLIENT = 'dynamic_agent_client'


def request(url, data=None, *, token=None, form=False):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    if data is not None:
        headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
        data = (urlencode(data) if form else json.dumps(data)).encode()
    return urlopen(Request(url, data, headers), timeout=30)


def metadata():
    with request(ISSUER + '/.well-known/openid-configuration') as response:
        return json.load(response)


def token_request(**params):
    with request(TOKEN, dict(params, resource=API), form=True) as response:
        return json.load(response)


def completed_text(events):
    pieces = []
    for line in events:
        if not line.startswith(b'data:'):
            continue
        data = line[5:].strip()
        if data == b'[DONE]':
            break
        event = json.loads(data)
        kind = event.get('type')
        if kind == 'response.output_text.delta':
            pieces.append(event['delta'])
        elif kind == 'response.completed' and ''.join(pieces).strip():
            return ''.join(pieces).strip()
        elif kind in ('error', 'response.failed', 'response.incomplete'):
            break
    raise ValueError('ChatGPT no completó una respuesta de texto.')


def trusted_endpoint(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != 'auth.openai.com':
        raise ValueError('El servidor de identidad devolvió un endpoint inesperado.')
    return url


class ChatGPTProvider:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = RLock()
        self.pending = None
        self.error = ''
        self.catalog = []

    def load(self, name):
        file = self.directory / name
        return json.loads(file.read_text()) if file.is_file() else {}

    def save(self, name, data):
        with tempfile.NamedTemporaryFile('w', dir=self.directory, delete=False) as handle:
            json.dump(data, handle)
        Path(handle.name).replace(self.directory / name)

    def status(self):
        with self.lock:
            saved = self.load('chatgpt.json')
            return dict(available=bool(importlib.util.find_spec('jwt')), email=saved.get('email'),
                        connected=bool(saved), error=self.error)

    def host_id(self):
        host = self.load('host.json').get('id')
        if not host:
            host = uuid.uuid4().urn
            self.save('host.json', dict(id=host))
        return host

    def start(self, redirect):
        if not self.status()['available']:
            raise ValueError('Instalá el soporte de inicio de sesión con ./setup.sh.')
        with self.lock:
            self.error = ''
            saved = self.load('chatgpt.json')
            state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            params = dict(client_id=saved.get('client_id', CLIENT), ext_agent_host_id=self.host_id(),
                          response_type='code', redirect_uri=redirect, scope=SCOPES, resource=API,
                          state=state, nonce=nonce, code_challenge_method='S256', code_challenge=challenge)
            if not saved:
                params['agent_name_hint'] = 'Lector'
            else:
                params['id_token_hint'] = saved['id_token']
            self.pending = (time.monotonic() + 600, state, nonce, verifier, redirect, saved)
            return ISSUER + '/api/accounts/authorize?' + urlencode(params)

    def finish(self, query, redirect):
        import jwt
        with self.lock:
            args = parse_qs(query)
            state = args.get('state', [''])[0]
            if not self.pending or not secrets.compare_digest(state, self.pending[1]):
                raise ValueError('Solicitud de inicio de sesión inválida o vencida.')
            until, _, nonce, verifier, expected_redirect, previous = self.pending
            self.pending = None
            try:
                if time.monotonic() > until or redirect != expected_redirect:
                    raise ValueError('El inicio de sesión venció. Volvé a intentarlo.')
                if 'error' in args:
                    raise ValueError('El inicio de sesión fue cancelado o se rechazaron los permisos.')
                client = args.get('client_id', [previous.get('client_id', '')])[0]
                if not client or client == CLIENT or (previous and client != previous['client_id']):
                    raise ValueError('El registro de cliente devuelto es inválido.')
                credentials = token_request(grant_type='authorization_code', client_id=client,
                                            code=args['code'][0], code_verifier=verifier, redirect_uri=redirect)
                jwks = jwt.PyJWKClient(trusted_endpoint(metadata()['jwks_uri']), timeout=12)
                signing = jwks.get_signing_key_from_jwt(credentials['id_token']).key
                identity = jwt.decode(credentials['id_token'], signing, algorithms=['RS256'],
                                      issuer=ISSUER, audience=client,
                                      options={'require': ['sub', 'exp', 'nonce', 'iss', 'aud']})
                if identity['nonce'] != nonce or (previous and identity['sub'] != previous['subject']):
                    raise ValueError('La identidad validada no coincide con la sesión.')
                self.store_credentials(credentials, dict(client_id=client, subject=identity['sub'],
                                                         email=identity.get('email'), id_token=credentials['id_token']))
                self.catalog = []
                return 'Cuenta conectada. Volvé a la pestaña del lector.'
            except (ValueError, KeyError, URLError, TimeoutError, jwt.PyJWTError):
                self.error = 'No se pudo vincular ChatGPT. Revisá los permisos del plan y volvé a intentar.'
                return self.error

    def store_credentials(self, fresh, saved):
        scopes = set(fresh.get('scope', ' '.join(saved.get('scopes', []))).split())
        if not REQUIRED <= scopes:
            raise ValueError('La cuenta no concedió el uso de su plan.')
        values = {key: fresh[key] for key in ('access_token', 'refresh_token')}
        self.save('chatgpt.json', dict(saved, **values, scopes=sorted(scopes),
                                       expiry=time.time() + int(fresh['expires_in'])))

    def logout(self):
        with self.lock:
            saved = self.load('chatgpt.json')
            revoked = True
            if saved:
                try:
                    endpoint = trusted_endpoint(metadata()['revocation_endpoint'])
                    with request(endpoint, dict(token=saved['refresh_token'], token_type_hint='refresh_token',
                                                client_id=saved['client_id']), form=True):
                        pass
                except (ValueError, KeyError, URLError, TimeoutError):
                    revoked = False
            (self.directory / 'chatgpt.json').unlink(missing_ok=True)
            self.catalog = []
            self.pending = None
            self.error = '' if revoked else 'Sesión local cerrada. Podés revocar el acceso en la configuración de ChatGPT.'
            return revoked

    def models(self):
        with self.lock:
            return list(self._session_models()[1])

    def _session_models(self):
        saved = self.load('chatgpt.json')
        if not saved:
            raise ValueError('Primero conectá tu cuenta de ChatGPT.')
        if time.time() >= saved['expiry'] - 20:
            fresh = token_request(grant_type='refresh_token', client_id=saved['client_id'],
                                  refresh_token=saved['refresh_token'])
            self.store_credentials(fresh, saved)
            saved = self.load('chatgpt.json')
        token = saved['access_token']
        if not self.catalog:
            with request(API + '/models', token=token) as response:
                self.catalog = [m['slug'] for m in json.load(response).get('models', [])
                                if m.get('visibility') == 'list']
        return token, self.catalog

    def answer(self, question, excerpts, history, model=''):
        with self.lock:
            token, models = self._session_models()
            if not models:
                raise ValueError('La cuenta no ofrece modelos disponibles.')
            if model and model not in models:
                raise ValueError('Elegí un modelo disponible en tu cuenta de ChatGPT.')
            model = model or models[0]
        content = json.dumps(dict(question=question, excerpts=excerpts, history=history), ensure_ascii=False)
        payload = dict(model=model, instructions=INSTRUCTIONS, stream=True, store=False,
                       input=[dict(role='user', content=content)])
        with request(API + '/responses', payload, token=token) as response:
            return completed_text(response)
