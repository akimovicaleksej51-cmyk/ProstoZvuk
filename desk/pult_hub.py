#!/usr/bin/env python3
# «Пульт с телефона» для «Просто Свет»: посредник между программой на ноутбуке и телефоном.
# Только стандартная библиотека Python 3. Порт 8770.
import asyncio, base64, hashlib, hmac, json, os, secrets, socket, struct, sys, time

PORT = 8770
# страница пульта для планшета сама обновляется с сайта программы (нужен интернет на ноутбуке; без него — последняя скачанная копия)
REMOTE = 'https://akimovicaleksej51-cmyk.github.io/ProstoZvuk/svet/pult_tablet.html'   # (старое имя, оставлено для совместимости)
GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
HERE = os.path.dirname(os.path.abspath(__file__))
APP = set(); PHONES = set()
LAST = {'state': None, 'thumbs': None}

# ---------- общее состояние: «Идёт шоу», код доступа (файл лежит рядом, его же читает пульт микшера) ----------
STATE_FILE = os.path.join(HERE, 'pult_state.json')
SHOW_MAX = 14 * 3600        # забыли выключить «Идёт шоу» — через 14 часов обновления включатся сами
ST = {'show': 0, 'salt': '', 'pin': '', 'secret': ''}
APPINFO = {'t': 0.0, 'hb': False}      # когда программа последний раз подавала признаки жизни
CHK = {'titan': None, 'mixer': None}   # проверки на ноутбуке для экрана «Всё ли готово»
FAILS = {}                             # адрес → [сколько раз ошиблись кодом, до какого времени ждать]
# сюда мост подставляет свои функции (свет держит он, а не браузер)
LIGHT = {'emerg': None, 'info': None, 'release': None}

def load_state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f: d = json.load(f)
        for k in ST:
            if k in d: ST[k] = d[k]
    except Exception: pass
    if not ST['secret']: ST['secret'] = secrets.token_hex(16)

def save_state():
    tmp = STATE_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f: json.dump(ST, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e: print('Не могу записать настройки пульта:', e, flush=True)

load_state()

def show_on(): return bool(ST['show']) and 0 <= time.time() - ST['show'] < SHOW_MAX
def pin_hash(pin): return hashlib.pbkdf2_hmac('sha256', str(pin).encode(), ST['salt'].encode(), 60000).hex()
def token(): return hmac.new(ST['secret'].encode(), ST['pin'].encode(), 'sha256').hexdigest()[:40]
def set_pin(pin):
    pin = ''.join(c for c in str(pin or '') if c.isdigit())[:12]
    if pin and len(pin) < 4: return False
    ST['salt'] = secrets.token_hex(8); ST['secret'] = secrets.token_hex(16)
    ST['pin'] = pin_hash(pin) if pin else ''
    FAILS.clear(); save_state(); return True

def app_alive():
    # старая программа не шлёт «я жива» — тогда верим самому соединению
    return bool(APP) and (not APPINFO['hb'] or time.time() - APPINFO['t'] < 5)

def hub_msg(ws=None):
    m = {'type': 'hub', 'v': 2, 'phones': len(PHONES), 'app': app_alive(), 'conn': bool(APP), 'show': show_on(), 'pin': bool(ST['pin']),
         'titan': CHK['titan'], 'mixer': CHK['mixer'], 'light': LIGHT['info']() if LIGHT['info'] else None}
    if ws is not None: m['auth'] = ws.auth
    return json.dumps(m, ensure_ascii=False)

ORIGINS = ('https://akimovicaleksej51-cmyk.github.io', 'null', 'file://')
def app_allowed(peer, origin):
    """Программой может представиться только этот же компьютер, а не любой телефон в сети и не любой сайт в браузере."""
    if peer not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'): return False
    if not origin or origin in ORIGINS: return True
    h = origin.split('://', 1)[-1].split(':')[0]
    return h in ('localhost', '127.0.0.1')

async def push_hub():
    for c in list(APP) + list(PHONES): await c.send(hub_msg(c))

async def hub_cmd(ws, j, is_app, peer):
    act = j.get('act')
    if act == 'show':
        ST['show'] = time.time() if j.get('on') else 0; save_state()
        print('Режим «Идёт шоу» ' + ('включён: обновления на паузе.' if ST['show'] else 'выключен.'), flush=True)
    elif act == 'pin' and is_app:          # менять код можно только в программе на ноутбуке
        ok = set_pin(j.get('pin')); await ws.send(json.dumps({'type': 'pinset', 'ok': ok}))
        if ok:
            for p in PHONES: p.auth = not ST['pin']
            print('Код для планшета ' + ('установлен.' if ST['pin'] else 'убран.'), flush=True)
    elif act == 'emerg' and LIGHT['emerg']: LIGHT['emerg'](bool(j.get('on')))
    elif act == 'release' and LIGHT['release']: LIGHT['release']()
    else: return
    await push_hub()

async def try_auth(ws, j, peer):
    n, until = FAILS.get(peer, (0, 0)); now = time.time(); ok = False
    if j.get('token'): ok = hmac.compare_digest(str(j['token']).encode(), token().encode())
    elif now < until:
        await ws.send(json.dumps({'type': 'auth', 'ok': False, 'wait': int(until - now) + 1})); return
    else:
        h = await asyncio.get_running_loop().run_in_executor(None, pin_hash, str(j.get('pin', ''))[:12])
        ok = hmac.compare_digest(h, ST['pin'])
        if not ok:
            n += 1; FAILS[peer] = (n, now + min(600, 30 * 2 ** (n - 5)) if n >= 5 else 0)
    if ok:
        FAILS.pop(peer, None); ws.auth = True
        await ws.send(json.dumps({'type': 'auth', 'ok': True, 'token': token()}))
        for k in ('thumbs', 'state'):
            if LAST[k]: await ws.send(LAST[k])
        await ws.send(hub_msg(ws))
    else: await ws.send(json.dumps({'type': 'auth', 'ok': False, 'old': bool(j.get('token'))}))

def _checks():
    try:
        s = socket.create_connection(('127.0.0.1', 8790), timeout=.5); s.close(); CHK['mixer'] = True
    except OSError: CHK['mixer'] = False
    if os.name == 'nt':
        try:
            import subprocess
            txt = subprocess.run(['tasklist', '/fo', 'csv', '/nh'], capture_output=True, text=True, timeout=6, errors='replace', creationflags=0x08000000).stdout.lower()
            CHK['titan'] = 'titan' in txt
        except Exception: CHK['titan'] = None

async def ticker():
    n = 0; loop = asyncio.get_running_loop()
    while True:
        try:
            if n % 5 == 0 and (APP or PHONES): await loop.run_in_executor(None, _checks)
            await push_hub()
            for p in list(PHONES):
                if p.late and p.auth and LAST['state']: p.late = False; p.push(LAST['state'], 200000)
        except Exception: pass
        n += 1; await asyncio.sleep(2)

def ips():
    out = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('8.8.8.8', 80)); out.add(s.getsockname()[0]); s.close()
    except Exception: pass
    try:
        for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET): out.add(i[4][0])
    except Exception: pass
    try:
        import subprocess
        if os.name == 'nt':   # Windows: адреса из ipconfig
            import re
            txt = subprocess.run(['ipconfig'], capture_output=True, text=True, timeout=3, errors='replace').stdout
            for m in re.finditer(r'IPv4[^:]*:\s*([0-9.]+)', txt): out.add(m.group(1))
        else:
            txt = subprocess.run(['ifconfig'], capture_output=True, text=True, timeout=3).stdout
            for line in txt.splitlines():
                line = line.strip()
                if line.startswith('inet ') and ' netmask ' in line: out.add(line.split()[1])
    except Exception: pass
    return sorted(i for i in out if not i.startswith('127.') and not i.startswith('169.254.'))

class WS:
    def __init__(self, r, w): self.r, self.w, self.open, self.auth, self.late = r, w, True, True, False
    async def send(self, text):
        if not self.open: return
        data = text.encode('utf-8'); n = len(data)
        head = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack('>H', n) if n < 65536 else bytes([127]) + struct.pack('>Q', n))
        try: self.w.write(head + data); await self.w.drain()
        except Exception: self.open = False
    def push(self, text, limit):
        """Живой свет и состояние: не ждём медленный планшет. Если у него ещё не ушло прошлое — этот кадр пропускаем, следующий свежее."""
        if not self.open: return
        try:
            if self.w.transport.get_write_buffer_size() > limit: self.late = limit > 9000 or self.late; return
            data = text.encode('utf-8'); n = len(data)
            self.w.write((bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack('>H', n) if n < 65536 else bytes([127]) + struct.pack('>Q', n))) + data)
        except Exception: self.open = False
    async def recv(self):
        buf = b''
        while True:
            h = await self.r.readexactly(2); op = h[0] & 15; fin = h[0] & 128; n = h[1] & 127
            if n == 126: n = struct.unpack('>H', await self.r.readexactly(2))[0]
            elif n == 127: n = struct.unpack('>Q', await self.r.readexactly(8))[0]
            mask = await self.r.readexactly(4) if h[1] & 128 else b'\0\0\0\0'
            if n > 32 * 1024 * 1024: self.open = False; return None
            p = bytearray(await self.r.readexactly(n))
            if h[1] & 128 and n:     # одним действием: по байту большие сообщения разбирались сотни миллисекунд и держали весь мост
                p = bytearray((int.from_bytes(p, 'big') ^ int.from_bytes((mask * (n // 4 + 1))[:n], 'big')).to_bytes(n, 'big'))
            if op == 8: self.open = False; return None
            if op == 9:
                try: self.w.write(bytes([0x8A, len(p)]) + bytes(p)); await self.w.drain()
                except Exception: pass
                continue
            if op in (0, 1, 2):
                buf += bytes(p)
                if fin: return buf.decode('utf-8', 'replace')

async def http(w, code, ctype, body, extra=''):
    if isinstance(body, str): body = body.encode('utf-8')
    w.write((f'HTTP/1.1 {code}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\nCache-Control: no-store\r\n'
             'Access-Control-Allow-Origin: *\r\nAccess-Control-Allow-Private-Network: true\r\n'
             'Access-Control-Allow-Headers: *\r\nConnection: close\r\n' + extra + '\r\n').encode() + body)
    try: await w.drain()
    except Exception: pass
    w.close()

async def hub_count():
    await push_hub()
    print(f'Телефонов на связи: {len(PHONES)}   Программа «Просто Свет»: {"на связи" if APP else "нет"}', flush=True)

async def handle(r, w):
    ensure_updater()
    try:
        req = (await r.readuntil(b'\r\n\r\n')).decode('latin-1')
    except Exception:
        w.close(); return
    line = req.split('\r\n')[0].split(' ')
    method, path = line[0], (line[1] if len(line) > 1 else '/')
    hd = {k.strip().lower(): v.strip() for k, v in (l.split(':', 1) for l in req.split('\r\n')[1:] if ':' in l)}
    if method == 'OPTIONS': return await http(w, '204 No Content', 'text/plain', b'')
    if hd.get('upgrade', '').lower() == 'websocket':
        key = hd.get('sec-websocket-key', '').encode()
        acc = base64.b64encode(hashlib.sha1(key + GUID).digest()).decode()
        w.write(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                 f'Sec-WebSocket-Accept: {acc}\r\n\r\n').encode()); await w.drain()
        ws = WS(r, w); is_app = path.startswith('/app'); peer = (w.get_extra_info('peername') or ('?',))[0]
        if is_app and not app_allowed(peer, hd.get('origin', '')): w.close(); return
        ws.auth = is_app or not ST['pin']
        (APP if is_app else PHONES).add(ws)
        if is_app: APPINFO.update(t=time.time(), hb=False)
        if not is_app and ws.auth:
            for k in ('thumbs', 'state'):
                if LAST[k]: await ws.send(LAST[k])
        await hub_count()
        try:
            while True:
                m = await ws.recv()
                if m is None: break
                if is_app:
                    if m.startswith('{"type":"lv"'):          # живой свет, 30 раз в секунду: сразу дальше
                        APPINFO['t'] = time.time()
                        for p in list(PHONES):
                            if p.auth: p.push(m, 6000)
                        continue
                    try: j = json.loads(m); t = j.get('type')
                    except Exception: continue
                    APPINFO['t'] = time.time()
                    if t == 'hb': APPINFO['hb'] = True; continue
                    if t == 'hubcmd': await hub_cmd(ws, j, True, peer); continue
                    if t in LAST: LAST[t] = m
                    for p in list(PHONES):
                        if not p.auth: continue
                        if t == 'state': p.push(m, 200000)
                        else: await p.send(m)
                else:
                    try: j = json.loads(m)
                    except Exception: continue
                    if j.get('type') == 'auth' and ST['pin']: await try_auth(ws, j, peer); continue
                    if not ws.auth: continue          # без кода планшет ничего не видит и ничем не управляет
                    if j.get('type') == 'hubcmd': await hub_cmd(ws, j, False, peer); continue
                    if j.get('type') == 'cmd':
                        for a in list(APP): await a.send(json.dumps(j))
        except Exception:
            pass
        finally:
            (APP if is_app else PHONES).discard(ws)
            try: w.close()
            except Exception: pass
            await hub_count()
        return
    if path.startswith('/ver'):
        return await http(w, '200 OK', 'application/json', json.dumps({'v': page_ver(), 'show': show_on()}))
    if path.startswith('/info'):
        return await http(w, '200 OK', 'application/json', json.dumps({'ips': ips(), 'port': PORT}))
    if path in ('/', '/index.html', '/phone', '/tablet') or path.startswith('/?'):
        name = 'pult_phone.html' if path == '/phone' or not os.path.exists(os.path.join(HERE, 'pult_tablet.html')) else 'pult_tablet.html'
        with open(os.path.join(HERE, name), 'rb') as f: body = f.read()
        return await http(w, '200 OK', 'text/html; charset=utf-8', body)
    return await http(w, '404 Not Found', 'text/plain; charset=utf-8', 'нет такой страницы')

# Автообновление всего комплекта с сайта программы (репозиторий ProstoZvuk):
#   страницы (пульт планшета, пульт микшера) — сразу; программы на Python и start.ps1 — со следующего запуска ярлыка.
SITE = 'https://akimovicaleksej51-cmyk.github.io/ProstoZvuk/'
FILES = [   # (путь на сайте, файл рядом, проверка, когда заработает)
    ('svet/pult_tablet.html', 'pult_tablet.html', 'Просто Свет — планшет', 'iPad перезагрузит пульт сам'),
    ('mixer/index.html', os.path.join('mixer', 'index.html'), '<title>Пульт XR', 'страница микшера обновится сама'),
    ('desk/pult_hub.py', 'pult_hub.py', 'py', 'после перезапуска ярлыка'),
    ('desk/artnet_bridge.py', 'artnet_bridge.py', 'py', 'после перезапуска ярлыка'),
    ('mixer/xair_bridge.py', os.path.join('mixer', 'xair_bridge.py'), 'py', 'после перезапуска ярлыка'),
    ('desk/start.ps1', 'start.ps1', 'Просто Свет', 'после перезапуска ярлыка'),
]

def _fetch_one(url, rel, check, when):
    import urllib.request
    try:
        req = urllib.request.Request(SITE + url + '?t=' + str(int(__import__('time').time())), headers={'Cache-Control': 'no-cache', 'User-Agent': 'ProstoSvet-pult'})
        body = urllib.request.urlopen(req, timeout=8).read()
    except Exception:
        # на Mac у Python часто нет своих сертификатов — тогда качаем системным curl (проверка сертификата остаётся)
        try:
            import subprocess
            body = subprocess.run(['curl', '-fsSL', '--max-time', '10', SITE + url + '?t=' + str(int(__import__('time').time()))], capture_output=True, timeout=15).stdout
        except Exception:
            return False
    if len(body) < 1000: return False
    if check == 'py':
        try: compile(body.decode('utf-8'), rel, 'exec')       # битый файл не ставим
        except Exception: return False
    elif check.encode('utf-8') not in body:
        return False
    path = os.path.join(HERE, rel)
    try:
        with open(path, 'rb') as f:
            if f.read() == body: return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.new'
    with open(tmp, 'wb') as f: f.write(body)
    os.replace(tmp, path)
    print('Обновлено с сайта: %s — %s.' % (rel, when), flush=True)
    return True

def _fetch_page():
    for x in FILES:
        if show_on(): return          # идёт шоу — ничего не меняем
        try: _fetch_one(*x)
        except Exception: pass

async def updater():
    if os.environ.get('PULT_NO_UPDATE'): return
    loop = asyncio.get_running_loop()
    while True:
        try:
            if not show_on(): await loop.run_in_executor(None, _fetch_page)
        except Exception: pass
        await asyncio.sleep(120)

_UPD = [False]; _TICK = [False]
def ensure_updater():
    if not _TICK[0]:
        _TICK[0] = True
        try: asyncio.get_running_loop().create_task(ticker())
        except RuntimeError: _TICK[0] = False
    # запускается сам при первом обращении (и когда пульт работает внутри моста)
    if _UPD[0]: return
    _UPD[0] = True
    try: asyncio.get_running_loop().create_task(updater())
    except RuntimeError: _UPD[0] = False

def page_ver():
    try:
        with open(os.path.join(HERE, 'pult_tablet.html'), 'rb') as f: return hashlib.sha1(f.read()).hexdigest()[:10]
    except OSError:
        return '0'

async def main():
    try:
        srv = await asyncio.start_server(handle, '0.0.0.0', PORT)
    except OSError:
        print(f'Порт {PORT} занят: похоже, «Пульт» уже запущен в другом окне. Закройте лишнее окно.'); return
    print('=' * 60)
    print('  ПУЛЬТ С ТЕЛЕФОНА / ПЛАНШЕТА запущен. Не закрывайте это окно.')
    print('=' * 60)
    a = ips()
    print('\n  На телефоне или iPad откройте в Safari:\n')
    for ip in a: print(f'      http://{ip}:{PORT}')
    if not a: print('      (сеть не найдена — подключите ноутбук к Wi‑Fi или к раздаче с телефона)')
    print('\n  Телефон и ноутбук должны быть в одной сети Wi‑Fi.')
    print('  В «Просто Свете» нажмите «📱 Пульт с телефона» (вкладка «Экран»).\n')
    ensure_updater()
    async with srv: await srv.serve_forever()

if __name__ == '__main__':
    try: asyncio.run(main())
    except KeyboardInterrupt: pass
