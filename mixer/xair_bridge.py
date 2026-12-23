#!/usr/bin/env python3
"""Пульт XR — мост между планшетом и микшером Behringer X Air (XR12 / XR16 / XR18) и X32 (X32 / Producer / Compact / Rack).

Запуск:  python3 xair_bridge.py            (сам найдёт пульт в сети)
         python3 xair_bridge.py 192.168.1.20   (адрес пульта вручную)

Что делает:
  * раздаёт страницу пульта по адресу http://<адрес этого компьютера>:8790
    (её открывают на планшете в браузере, можно «Добавить на главный экран»);
  * держит связь с микшером по OSC (UDP 10024): /xremote, индикаторы, анализатор;
  * передаёт команды планшета в микшер и обратно — всем подключённым планшетам сразу;
  * хранит пресеты в файле presets.json рядом с собой.
Нужен только Python 3.8+ — ничего доустанавливать не надо.
"""
import asyncio, base64, hashlib, hmac, json, math, secrets, os, re, socket, struct, sys, time, mimetypes

HTTP_PORT = 8790
MIXER_PORT = 10024          # X Air; X32 отвечает на 10023 — мост определяет сам
XAIR_PORT, X32_PORT = 10024, 10023
HERE = os.path.dirname(os.path.abspath(__file__))
PRESETS = os.path.join(HERE, 'presets.json')
META = os.path.join(HERE, 'names.json')
SNAPS = os.path.join(HERE, 'snapshots')
MONS = os.path.join(HERE, 'monitors.json')
WS_MAGIC = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

# ---------------- OSC ----------------
def _pad(b):
    return b + b'\0' * (4 - len(b) % 4)

def osc_msg(addr, *args):
    tags = ','; data = b''
    for a in args:
        if isinstance(a, bool): a = int(a)
        if isinstance(a, int): tags += 'i'; data += struct.pack('>i', a)
        elif isinstance(a, float): tags += 'f'; data += struct.pack('>f', a)
        elif isinstance(a, (bytes, bytearray)): tags += 'b'; data += struct.pack('>i', len(a)) + bytes(a) + b'\0' * ((4 - len(a) % 4) % 4)
        else: tags += 's'; data += _pad(str(a).encode('utf-8'))
    return _pad(addr.encode()) + _pad(tags.encode()) + data

def osc_parse(pkt):
    def rstr(p):
        e = pkt.index(b'\0', p); s = pkt[p:e].decode('utf-8', 'replace'); return s, (e + 4) & ~3
    addr, p = rstr(0)
    if p >= len(pkt): return addr, []
    tags, p = rstr(p); args = []
    for t in tags[1:]:
        if t == 'i': args.append(struct.unpack('>i', pkt[p:p+4])[0]); p += 4
        elif t == 'f': args.append(round(struct.unpack('>f', pkt[p:p+4])[0], 6)); p += 4
        elif t == 's': s, p = rstr(p); args.append(s)
        elif t == 'b':
            n = struct.unpack('>i', pkt[p:p+4])[0]; p += 4; args.append(pkt[p:p+n]); p += (n + 3) & ~3
    return addr, args

def meter_values(blob):
    """Блоб индикаторов: int32 количество + N int16 (1/256 дБ). Порядок байт определяем сами."""
    if len(blob) < 6: return []
    for end in ('<', '>'):
        n = struct.unpack(end + 'i', blob[:4])[0]
        if 0 < n <= (len(blob) - 4) // 2 + 1 and n < 400:
            vals = struct.unpack(end + '%dh' % n, blob[4:4 + 2 * n])
            if all(-32768 <= v <= 2560 for v in vals):
                return [round(v / 256.0, 1) for v in vals]
    n = (len(blob) - 4) // 2
    return [round(v / 256.0, 1) for v in struct.unpack('<%dh' % n, blob[4:4 + 2 * n])]

# ---------------- X32: перевод адресов ----------------
# Планшет устроен под X Air. Для X32 мост переводит адреса туда и обратно:
#   /lr/…            ↔ /main/st/…            (главный выход)
#   /bus/1…6/…       ↔ /bus/01…06/…
#   /rtn/aux/…       ↔ /auxin/01/…           (AUX-вход, обычно плеер)
#   /rtn/1…4/…       ↔ /fxrtn/01,03,05,07/…  (возвраты эффектов 1–4, стерео)
#   /ch/NN/mix/07…10 ↔ /ch/NN/mix/<шина, которая кормит эффект 1–4>/level (по умолчанию шины 13–16)
#   /headamp/NN/…    ↔ /headamp/<вход канала NN, 000…>/…
#   /-stat/solosw/NN ↔ своя нумерация X32
class X32Map:
    # соло: 1–16 каналы; 17 AUX; 18–21 возвраты FX; 22–37 шины 1–16
    SOLO = dict([(17, 33), (18, 41), (19, 43), (20, 45), (21, 47)] + [(21 + b, 48 + b) for b in range(1, 17)])
    def __init__(self):
        # пока пульт не ответил, что куда подключено, — ничего не угадываем и туда не пишем
        self.ha = {c: None for c in range(1, 17)}        # канал → номер предусилителя (/-ha/NN/index)
        self.fxbus = {f: None for f in range(1, 5)}      # эффект → шина, которая его кормит (/fx/N/source/l)
    def to_mixer(self, a):
        """адрес планшета → адрес X32 (None — слать нельзя)"""
        m = re.match(r'^/ch/(\d\d)/mix/(\d\d)/level$', a)
        if m:
            n = int(m.group(2))
            if 7 <= n <= 10:                              # на языке планшета 07–10 — посылы на эффекты
                b = self.fxbus[n - 6]
                return None if b is None else '/ch/%s/mix/%02d/level' % (m.group(1), b)
            return a
        m = re.match(r'^/ch/(\d\d)/bus/(\d\d)/(level|on)$', a)   # посыл на шину 1–16
        if m: return '/ch/%s/mix/%s/%s' % m.groups()
        m = re.match(r'^/headamp/(\d\d)/(gain|phantom)$', a)
        if m:
            i = self.ha.get(int(m.group(1)))
            return None if i is None else '/headamp/%03d/%s' % (i, m.group(2))
        m = re.match(r'^/rtn/aux(/.*)?$', a)
        if m: return '/auxin/01' + (m.group(1) or '')
        m = re.match(r'^/rtn/([1-4])(/.*)?$', a)
        if m: return '/fxrtn/%02d' % (2 * int(m.group(1)) - 1) + (m.group(2) or '')
        m = re.match(r'^/bus/(\d{1,2})(/.*)?$', a)
        if m: return '/bus/%02d' % int(m.group(1)) + (m.group(2) or '')
        m = re.match(r'^/lr(/.*)?$', a)
        if m: return '/main/st' + (m.group(1) or '')
        m = re.match(r'^/-stat/solosw/(\d\d)$', a)
        if m:
            n = int(m.group(1)); return '/-stat/solosw/%02d' % self.SOLO.get(n, n)
        return a
    def from_mixer(self, a, args):
        """адрес X32 → список адресов планшета (пустой — не нужен планшету)"""
        m = re.match(r'^/-ha/(\d\d)/index$', a)
        if m and args:
            c = int(m.group(1)) + 1
            if c <= 16: self.ha[c] = int(args[0]) if 0 <= int(args[0]) <= 127 else None
            return []
        m = re.match(r'^/fx/([1-4])/source/l$', a)
        if m and args:
            src = int(args[0])
            self.fxbus[int(m.group(1))] = src if 1 <= src <= 16 else None   # INS — эффект в разрыве, посыла нет
            return []
        m = re.match(r'^/ch/(\d\d)(/.*)$', a)
        if m:
            if int(m.group(1)) > 16: return []
            mm = re.match(r'^/mix/(\d\d)/on$', m.group(2))
            if mm: return ['/ch/%s/bus/%s/on' % (m.group(1), mm.group(1))]
            mm = re.match(r'^/mix/(\d\d)/level$', m.group(2))
            if mm:
                b = int(mm.group(1)); out = ['/ch/%s/bus/%02d/level' % (m.group(1), b)]
                if b <= 6: out.append(a)
                out += ['/ch/%s/mix/%02d/level' % (m.group(1), 6 + f) for f, bb in self.fxbus.items() if bb == b]
                return out
            if re.match(r'^/mix/\d\d/', m.group(2)): return []
            return [a]
        m = re.match(r'^/headamp/(\d\d\d)/(gain|phantom)$', a)
        if m:
            i = int(m.group(1)); return ['/headamp/%02d/%s' % (c, m.group(2)) for c, x in self.ha.items() if x == i]
        m = re.match(r'^/auxin/01(/.*)?$', a)
        if m: return ['/rtn/aux' + (m.group(1) or '')]
        m = re.match(r'^/fxrtn/(\d\d)(/.*)?$', a)
        if m:
            n = int(m.group(1)); return ['/rtn/%d' % ((n + 1) // 2) + (m.group(2) or '')] if n % 2 == 1 and n <= 7 else []
        m = re.match(r'^/bus/(\d\d)(/.*)?$', a)
        if m: return ['/bus/%d' % int(m.group(1)) + (m.group(2) or '')] if int(m.group(1)) <= 16 else []
        m = re.match(r'^/main/st(/.*)?$', a)
        if m: return ['/lr' + (m.group(1) or '')]
        m = re.match(r'^/-stat/solosw/(\d\d)$', a)
        if m:
            n = int(m.group(1)); inv = {v: k for k, v in self.SOLO.items()}
            if n <= 16: return [a]
            return ['/-stat/solosw/%02d' % inv[n]] if n in inv else []
        if a.startswith('/config/mute/') or a.startswith('/fx/'): return [a]
        return []

# ---- «Схема пульта»: что на X32 куда подключено. Только запросы, ничего не меняет ----
FXN = ("Холл (Hall)|Холл Ambience|Rich Plate|Комната (Room)|Камера (Chamber)|Пластина (Plate)|Vintage Reverb|Vintage Room|Gated Reverb|Reverse Reverb|"
       "Делей (Stereo Delay)|Делей 3-Tap|Делей 4-Tap|Хорус|Фленджер|Фазер|Dimensional Chorus|Mood Filter|Rotary Speaker|Панорама/тремоло|Sub Octaver|"
       "Делей + холл|Хорус + холл|Фленджер + холл|Делей + хорус|Делей + фленджер|Modulation Delay|Графический EQ (2 моно)|TruEQ (2 моно)|Графический EQ|TruEQ|"
       "Де-эссер (2 моно)|Де-эссер|Xtec EQ1 (2 моно)|Xtec EQ1|Xtec EQ5 (2 моно)|Xtec EQ5|Wave Designer|Лимитер").split('|')
RIN = ['XLR-входы 1–8', 'XLR-входы 9–16', 'XLR-входы 17–24', 'XLR-входы 25–32'] + \
      ['AES50 A %d–%d' % (i, i + 7) for i in range(1, 48, 8)] + ['AES50 B %d–%d' % (i, i + 7) for i in range(1, 48, 8)] + \
      ['USB с компьютера %d–%d' % (i, i + 7) for i in range(1, 32, 8)]
TAP = ['до обработки', 'до эквалайзера', 'после эквалайзера', 'не зависит от фейдера канала', 'после фейдера канала', 'подгруппа']

def x32_queries():
    q = []
    for c in range(1, 33):
        p = '/ch/%02d' % c
        q += [p + x for x in ('/config/name', '/config/source', '/mix/fader', '/mix/on', '/mix/st', '/grp/dca')] + ['/-ha/%02d/index' % (c - 1)]
        for b in range(1, 17): q += [p + '/mix/%02d/level' % b, p + '/mix/%02d/on' % b]
        q += [p + '/mix/%02d/type' % b for b in range(1, 17, 2)]
    for i in range(1, 9):
        q += ['/auxin/%02d/config/name' % i, '/auxin/%02d/config/source' % i, '/auxin/%02d/mix/fader' % i, '/auxin/%02d/mix/on' % i,
              '/fxrtn/%02d/config/name' % i, '/dca/%d/config/name' % i, '/fx/%d/type' % i, '/outputs/aux/%02d/src' % i if i <= 6 else '/dca/%d/on' % i]
    for f in range(1, 5): q += ['/fx/%d/source/l' % f, '/fx/%d/source/r' % f]
    for b in range(1, 17): q += ['/bus/%02d' % b + x for x in ('/config/name', '/mix/fader', '/mix/on', '/mix/st')] + ['/outputs/main/%02d/src' % b, '/outputs/p16/%02d/src' % b]
    for b in range(1, 17, 2): q.append('/config/buslink/%d-%d' % (b, b + 1))
    for b in range(1, 32, 2): q.append('/config/chlink/%d-%d' % (b, b + 1))
    for m in range(1, 7): q.append('/mtx/%02d/config/name' % m)
    q += ['/config/routing/IN/1-8', '/config/routing/IN/9-16', '/config/routing/IN/17-24', '/config/routing/IN/25-32', '/main/st/config/name']
    return q

def lvl(f):
    if f is None: return None
    if f <= 0: return -90.0
    d = f * 40 - 30 if f >= .5 else f * 80 - 50 if f >= .25 else f * 160 - 70 if f >= .0625 else f * 480 - 90
    return round(d, 1)

def x32_scheme(raw, info):
    g = lambda a, d=None: raw.get(a, d)
    n = lambda a: str(g(a, '') or '').strip()
    def src(i, c):
        if i is None: return '?'
        if i == 0: return 'ничего (OFF)'
        if i <= 32:
            blk = ['1-8', '9-16', '17-24', '25-32'][(i - 1) // 8]; r = g('/config/routing/IN/' + blk); k = (i - 1) % 8
            if r is None: return 'вход %d' % i
            if r < 4: return 'XLR-вход %d' % (r * 8 + k + 1)
            if r < 10: return 'AES50 A, %d' % ((r - 4) * 8 + k + 1)
            if r < 16: return 'AES50 B, %d' % ((r - 10) * 8 + k + 1)
            if r < 20: return 'USB с компьютера, %d' % ((r - 16) * 8 + k + 1)
            return 'вход %d' % i
        if i <= 38: return 'AUX-вход %d' % (i - 32)
        if i <= 40: return 'USB-плеер ' + 'LR'[i - 39]
        if i <= 48: return 'эффект %d %s' % ((i - 41) // 2 + 1, 'LR'[(i - 41) % 2])
        if i <= 64: return 'шина %d' % (i - 48)
        return 'источник %d' % i
    def out(i):
        if i is None: return '?'
        if i == 0: return None
        if i <= 3: return ['MAIN L', 'MAIN R', 'MAIN M/C'][i - 1]
        if i <= 19: b = i - 3; return 'шина %d%s' % (b, (' «%s»' % n('/bus/%02d/config/name' % b)) if n('/bus/%02d/config/name' % b) else '')
        if i <= 25: return 'матрица %d' % (i - 19)
        if i <= 57: return 'прямой выход канала %d' % (i - 25)
        return {74: 'монитор звукорежиссёра L', 75: 'монитор звукорежиссёра R', 76: 'Talkback'}.get(i, 'источник %d' % i)
    outs = [{'j': 'XLR-выход %d' % i, 's': g('/outputs/main/%02d/src' % i)} for i in range(1, 17)] + [{'j': 'AUX-выход %d' % i, 's': g('/outputs/aux/%02d/src' % i)} for i in range(1, 7)]
    prod = str(info.get('model', '')).upper() in ('X32P', 'X32C', 'X32RACK', 'M32R', 'M32C')
    if prod: outs = [o for k, o in enumerate(outs) if k < 8 or k >= 16]
    p16 = {g('/outputs/p16/%02d/src' % i) for i in range(1, 17)}
    fx = []
    for f in range(1, 9):
        t = g('/fx/%d/type' % f); l = g('/fx/%d/source/l' % f) if f <= 4 else 0
        fx.append({'n': f, 'type': (FXN[t] if f <= 4 and isinstance(t, int) and 0 <= t < len(FXN) else 'в разрыве (insert)' if f > 4 else 'тип %s' % t),
                   'bus': l if l and 1 <= l <= 16 else None, 'ins': f > 4 or l == 0})
    chs = []
    for c in range(1, 33):
        p = '/ch/%02d' % c; d = g(p + '/grp/dca') or 0
        chs.append({'n': c, 'name': n(p + '/config/name'), 'src': src(g(p + '/config/source'), c), 'si': g(p + '/config/source'), 'db': lvl(g(p + '/mix/fader')), 'on': g(p + '/mix/on', 1),
                    'lr': g(p + '/mix/st', 1), 'dca': [i + 1 for i in range(8) if d >> i & 1], 'link': g('/config/chlink/%d-%d' % (c - (c + 1) % 2, c + c % 2), 0)})
    buses = []
    for b in range(1, 17):
        o = b - (b + 1) % 2
        linked = bool(g('/config/buslink/%d-%d' % (o, o + 1), 0))
        jacks = [x['j'] for x in outs if x['s'] == b + 3]
        fxs = [x['n'] for x in fx if x['bus'] == b]
        sends = []
        for c in range(1, 33):
            lv = lvl(g('/ch/%02d/mix/%02d/level' % (c, o if linked else b)))
            if lv is not None and lv > -60 and g('/ch/%02d/mix/%02d/on' % (c, b), 1): sends.append([c, lv])
        tap = g('/ch/01/mix/%02d/type' % o)
        role = 'fx' if fxs else 'mon' if jacks or (b + 3) in p16 else 'grp' if g('/bus/%02d/mix/st' % b, 0) or tap == 5 else 'none'
        buses.append({'n': b, 'name': n('/bus/%02d/config/name' % b), 'role': role, 'jacks': jacks, 'fx': fxs, 'p16': (b + 3) in p16, 'linked': linked, 'db': lvl(g('/bus/%02d/mix/fader' % b)),
                      'on': g('/bus/%02d/mix/on' % b, 1), 'tap': TAP[tap] if isinstance(tap, int) and 0 <= tap < 6 else '', 'post': tap == 4, 'sends': sends})
    dcas = [{'n': i, 'name': n('/dca/%d/config/name' % i), 'ch': [c['n'] for c in chs if i in c['dca']]} for i in range(1, 9)]
    aux = [{'n': i, 'name': n('/auxin/%02d/config/name' % i), 'src': src(g('/auxin/%02d/config/source' % i), 0), 'db': lvl(g('/auxin/%02d/mix/fader' % i)), 'on': g('/auxin/%02d/mix/on' % i, 1)} for i in range(1, 9)]
    q = x32_queries()
    return {'model': info.get('model', ''), 'name': info.get('name', ''), 'fw': info.get('fw', ''), 'ch': chs, 'bus': buses, 'fx': fx, 'dca': dcas, 'aux': aux,
            'out': [{'j': x['j'], 't': out(x['s'])} for x in outs], 'miss': sum(1 for a in q if a not in raw), 'total': len(q), 'time': time.strftime('%d.%m %H:%M')}

def scheme_text(m):
    db = lambda v: '?' if v is None else '−∞' if v <= -90 else ('%+.1f' % v)
    nm = {c['n']: c['name'] for c in m['ch']}
    L = ['СХЕМА ПУЛЬТА %s %s (прошивка %s), %s' % (m['model'], m['name'], m['fw'], m['time']), 'Прочитано %d из %d параметров.' % (m['total'] - m['miss'], m['total']), '', 'КАНАЛЫ']
    for c in m['ch']:
        L.append('%2d  %-14s ← %-24s фейдер %s дБ%s%s%s' % (c['n'], c['name'] or '(без имени)', c['src'], db(c['db']), '' if c['on'] else ', MUTE', '' if c['lr'] else ', не идёт в MAIN', (', DCA ' + ', '.join(map(str, c['dca']))) if c['dca'] else ''))
    L += ['', 'AUX-ВХОДЫ'] + ['%2d  %-14s ← %-24s фейдер %s дБ%s' % (a['n'], a['name'] or '(без имени)', a['src'], db(a['db']), '' if a['on'] else ', MUTE') for a in m['aux']]
    L += ['', 'ШИНЫ (мониторы, эффекты, группы)']
    for b in m['bus']:
        r = {'fx': 'посыл на эффект ' + ', '.join(map(str, b['fx'])), 'mon': 'выход: ' + ', '.join(b['jacks'] + (['P16'] if b['p16'] else [])), 'grp': 'группа в MAIN', 'none': 'никуда не выведена'}[b['role']]
        L.append('%2d  %-14s %s; фейдер %s дБ%s%s%s' % (b['n'], b['name'] or '(без имени)', r, db(b['db']), '' if b['on'] else ', MUTE', ', стереопара' if b['linked'] else '', ('; посылы: ' + b['tap']) if b['tap'] else ''))
        if b['sends']: L.append('      идут: ' + ', '.join('%d%s %s дБ' % (c, (' ' + nm[c]) if nm[c] else '', db(v)) for c, v in b['sends']))
    L += ['', 'ЭФФЕКТЫ'] + ['%d  %s%s' % (f['n'], f['type'], (' ← шина %d' % f['bus']) if f['bus'] else ', в разрыве' if f['ins'] and f['n'] < 5 else '') for f in m['fx']]
    L += ['', 'DCA-ГРУППЫ'] + ['%d  %-14s каналы: %s' % (d['n'], d['name'] or '(без имени)', ', '.join(map(str, d['ch'])) or '—') for d in m['dca']]
    L += ['', 'ФИЗИЧЕСКИЕ ВЫХОДЫ'] + ['%-14s ← %s' % (o['j'], o['t'] or 'ничего') for o in m['out']]
    return '\n'.join(L) + '\n'

def x32_floats(blob):
    """Блоб индикаторов X32: int32 количество + N float32 (линейно, 1.0 = 0 дБFS)."""
    if len(blob) < 8: return []
    n = struct.unpack('<i', blob[:4])[0]
    if not (0 < n <= (len(blob) - 4) // 4): n = (len(blob) - 4) // 4
    vals = struct.unpack('<%df' % n, blob[4:4 + 4 * n])
    return [round(20 * math.log10(v), 1) if v > 1e-5 else -90.0 for v in vals]

def x32_rta(blob):
    """Анализатор X32 (/meters/15): int32 количество + 100 значений int16, 1/256 дБ."""
    n = (len(blob) - 4) // 2
    if n < 20: return []
    v = struct.unpack('<%dh' % n, blob[4:4 + 2 * n])
    if max(v) > 2560: v = struct.unpack('>%dh' % n, blob[4:4 + 2 * n])
    return [round(max(-128.0, min(10.0, x / 256.0)), 1) for x in v[:100]]

# ---------------- код доступа и «Идёт шоу»: общий файл с пультом света ----------------
_PS = {'t': None, 'd': {}}; FAILS = {}
def pult_state():
    for f in (os.path.join(os.path.dirname(HERE), 'pult_state.json'), os.path.join(HERE, 'pult_state.json')):
        try: t = (f, os.stat(f).st_mtime_ns)
        except OSError: continue
        if _PS['t'] != t: _PS['d'] = load_json(f, {}); _PS['t'] = t
        return _PS['d']
    return {}
def show_on(): t = pult_state().get('show') or 0; return bool(t) and 0 <= time.time() - t < 14 * 3600
def need_pin(): return bool(pult_state().get('pin'))
def pin_token(): d = pult_state(); return hmac.new(d.get('secret', '').encode(), d.get('pin', '').encode(), 'sha256').hexdigest()[:40]
def pin_ok(pin): d = pult_state(); return hmac.compare_digest(hashlib.pbkdf2_hmac('sha256', str(pin)[:12].encode(), d.get('salt', '').encode(), 60000).hex(), d.get('pin', ''))
def is_local(peer): return peer in ('127.0.0.1', '::1', '::ffff:127.0.0.1')
def desk_allowed(peer, origin):
    """Программой «Просто Свет» может представиться только этот же компьютер и только с её страницы."""
    if not is_local(peer): return False
    if not origin or origin in ('https://akimovicaleksej51-cmyk.github.io', 'null', 'file://'): return True
    return origin.split('://', 1)[-1].split(':')[0] in ('localhost', '127.0.0.1')

# ---------------- снимок всего пульта ----------------
def snap_addrs(x32, raw):
    A = []; add = lambda p, xs: A.extend(p + x for x in xs)
    eq = lambda n: ['/eq/on'] + ['/eq/%d/%s' % (b, k) for b in range(1, n + 1) for k in ('type', 'f', 'g', 'q')]
    dyn = ['/dyn/' + k for k in ('on', 'mode', 'det', 'env', 'thr', 'ratio', 'knee', 'mgain', 'attack', 'hold', 'release', 'mix', 'auto', 'pos', 'keysrc', 'filter/on', 'filter/type', 'filter/f')]
    gate = ['/gate/' + k for k in ('on', 'mode', 'thr', 'range', 'attack', 'hold', 'release', 'keysrc', 'filter/on', 'filter/type', 'filter/f')]
    if x32:
        mix = ['/mix/on', '/mix/fader', '/mix/st', '/mix/pan', '/mix/mono', '/mix/mlevel']
        sends = ['/mix/%02d/%s' % (b, k) for b in range(1, 17) for k in (('on', 'level', 'pan', 'type') if b % 2 else ('on', 'level'))]
        for c in range(1, 33): add('/ch/%02d' % c, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/preamp/trim', '/preamp/invert', '/preamp/hpon', '/preamp/hpslope', '/preamp/hpf', '/delay/on', '/delay/time', '/insert/on', '/insert/pos', '/insert/sel'] + gate + dyn + eq(4) + mix + sends)
        for i in range(1, 9): add('/auxin/%02d' % i, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/preamp/trim', '/preamp/invert'] + eq(4) + mix + sends)
        for i in range(1, 9): add('/fxrtn/%02d' % i, ['/config/name', '/config/color', '/grp/dca', '/grp/mute'] + eq(4) + mix + sends)
        msend = ['/mix/%02d/%s' % (b, k) for b in range(1, 7) for k in (('on', 'level', 'pan', 'type') if b % 2 else ('on', 'level'))]
        for b in range(1, 17): add('/bus/%02d' % b, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/insert/on', '/insert/pos', '/insert/sel'] + dyn + eq(6) + mix + msend)
        for m in range(1, 7): add('/mtx/%02d' % m, ['/config/name', '/config/color', '/preamp/invert', '/insert/on', '/insert/pos', '/insert/sel'] + dyn + eq(6) + ['/mix/on', '/mix/fader'])
        for m in ('/main/st', '/main/m'): add(m, ['/config/name', '/config/color', '/insert/on', '/insert/pos', '/insert/sel'] + dyn + eq(6) + ['/mix/on', '/mix/fader', '/mix/pan'] + msend)
        for d in range(1, 9): add('/dca/%d' % d, ['/on', '/fader', '/config/name', '/config/color'])
        A += ['/config/mute/%d' % i for i in range(1, 7)]
        for i in sorted({int(raw.get('/-ha/%02d/index' % c, -1)) for c in range(32)}): 
            if 0 <= i <= 127: add('/headamp/%03d' % i, ['/gain', '/phantom'])
        for f in range(1, 9): add('/fx/%d' % f, ['/type'] + ['/par/%02d' % k for k in range(1, 65 if f <= 4 else 33)])
    else:
        mix = ['/mix/on', '/mix/fader', '/mix/lr', '/mix/pan']
        sends = ['/mix/%02d/%s' % (b, k) for b in range(1, 11) for k in (('level', 'pan', 'tap') if b < 7 and b % 2 else ('level', 'tap') if b < 7 or b > 6 else ())]
        dyn = [x for x in dyn if 'pos' not in x]
        for c in range(1, 17): add('/ch/%02d' % c, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/preamp/rtntrim', '/preamp/rtnsw', '/preamp/invert', '/preamp/hpon', '/preamp/hpf', '/insert/on', '/insert/fxslot'] + gate + dyn + eq(4) + mix + sends); add('/headamp/%02d' % c, ['/gain', '/phantom'])
        for r in ('/rtn/aux', '/rtn/1', '/rtn/2', '/rtn/3', '/rtn/4'): add(r, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/preamp/rtntrim', '/preamp/rtnsw'] + eq(4) + mix + sends)
        for b in range(1, 7): add('/bus/%d' % b, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/insert/on', '/insert/fxslot'] + dyn + eq(6) + mix)
        for b in range(1, 5): add('/fxsend/%d' % b, ['/config/name', '/config/color', '/grp/dca', '/grp/mute', '/mix/on', '/mix/fader'])
        add('/lr', ['/config/name', '/insert/on', '/insert/fxslot'] + dyn + eq(6) + ['/mix/on', '/mix/fader', '/mix/pan'])
        for d in range(1, 5): add('/dca/%d' % d, ['/on', '/fader', '/config/name', '/config/color'])
        A += ['/config/mute/%d' % i for i in range(1, 5)]
        for f in range(1, 5): add('/fx/%d' % f, ['/type'] + ['/par/%02d' % k for k in range(1, 65)])
    return A

PAR = [(r'^/mix/fader$|^/fader$', 'громкость'), (r'^/mix/on$|^/on$', 'звук'), (r'^/mix/pan$', 'панорама'), (r'^/mix/(st|lr)$', 'идёт в зал'), (r'^/mix/mono$', 'идёт в центр'), (r'^/mix/mlevel$', 'уровень в центр'),
       (r'^/config/name$', 'имя'), (r'^/config/color$', 'цвет'), (r'^/grp/dca$', 'группы DCA'), (r'^/grp/mute$', 'группы mute'), (r'^/preamp/hpon$', 'срез низа'), (r'^/preamp/hpf$', 'частота среза низа'),
       (r'^/preamp/(trim|rtntrim)$', 'подстройка входа'), (r'^/preamp/invert$', 'переворот фазы'), (r'^/gain$', 'усиление'), (r'^/phantom$', '+48 В'), (r'^/eq/on$', 'эквалайзер'), (r'^/gate/on$', 'гейт'), (r'^/gate/thr$', 'порог гейта'), (r'^/gate/', 'настройки гейта'),
       (r'^/dyn/on$', 'компрессор'), (r'^/dyn/thr$', 'порог компрессора'), (r'^/dyn/mgain$', 'добавка компрессора'), (r'^/dyn/', 'настройки компрессора'), (r'^/insert/', 'разрыв (insert)'), (r'^/delay/', 'задержка'), (r'^/type$', 'вид эффекта'), (r'^/par/(\d\d)$', 'параметр')]

def snap_split(a):
    """адрес → (группа, остаток)"""
    m = re.match(r'^(/(?:ch|auxin|fxrtn|bus|mtx|dca|fx|headamp|rtn|fxsend)/[^/]+|/main/st|/main/m|/lr|/config/mute)(/.*)$', a)
    return (m.group(1), m.group(2)) if m else (a, '')

def snap_value(rest, v, grp=''):
    if v is None: return '?'
    if isinstance(v, str): return '«%s»' % v if v else 'пусто'
    db = lambda x: '−∞' if x is None or x <= -90 else ('%+.1f дБ' % x).replace('-', '−')
    if re.search(r'/(fader|level|mlevel)$', rest): return db(lvl(v))
    if rest in ('/mix/on', '/on') or re.search(r'/mix/\d\d/on$', rest): return 'открыт' if v else 'MUTE'
    if grp == '/config/mute': return 'включена' if v else 'выключена'
    if re.search(r'/(on|hpon|st|lr|mono|invert|phantom|auto)$', rest): return 'вкл' if v else 'выкл'
    if rest.endswith('/pan') and isinstance(v, float): p = round((v - .5) * 200); return 'центр' if not p else ('влево %d' % -p if p < 0 else 'вправо %d' % p)
    if rest == '/gain': return db(round(v * 72 - 12, 1))
    if rest == '/preamp/hpf': return '%d Гц' % round(20 * 20 ** v)
    if re.search(r'^/eq/\d/f$', rest): return '%d Гц' % round(20 * 1000 ** v)
    if re.search(r'^/eq/\d/g$', rest): return db(round(v * 30 - 15, 1))
    if re.search(r'^/eq/\d/q$', rest): return 'Q %.1f' % (10 * .03 ** v)
    if rest == '/gate/thr': return db(round(v * 80 - 80, 1))
    if rest == '/dyn/thr': return db(round(v * 60 - 60, 1))
    if rest in ('/grp/dca', '/grp/mute'): return ', '.join(str(i + 1) for i in range(8) if int(v) >> i & 1) or 'нет'
    return ('%.2f' % v).rstrip('0').rstrip('.') if isinstance(v, float) else str(v)

def snap_label(rest, busname):
    m = re.match(r'^/mix/(\d\d)/(on|level|pan|type|tap)$', rest)
    if m: return ('в «%s»: ' % busname(int(m.group(1)))) + {'on': 'звук', 'level': 'громкость', 'pan': 'панорама', 'type': 'откуда берётся', 'tap': 'откуда берётся'}[m.group(2)]
    m = re.match(r'^/eq/(\d)/(type|f|g|q)$', rest)
    if m: return 'эквалайзер, полоса %s: %s' % (m.group(1), {'type': 'вид', 'f': 'частота', 'g': 'громкость', 'q': 'ширина'}[m.group(2)])
    for rx, t in PAR:
        m = re.match(rx, rest)
        if m: return t + (' ' + str(int(m.group(1))) if t == 'параметр' else '')
    return rest.strip('/')

def snap_same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)): return abs(a - b) < .0007
    return a == b

# ---------------- состояние ----------------
class Bridge:
    def __init__(self, ip=None):
        self.ip = ip; self.info = {}; self.clients = set(); self.last_rx = 0
        self.port = XAIR_PORT; self.x32 = False; self.map = X32Map(); self.xm = {}; self.raw = {}; self.scheme = None; self.scanning = False
        self.sel = 1; self.cache = {}; self.meter_t = {}; self.found = {}; self.grab = None; self.rx = {}; self.snapping = False; self.mons = load_json(MONS, {}); self.desk_last = ''
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(('0.0.0.0', 0)); self.sock.setblocking(False)

    def send(self, addr, *args):
        if not self.ip: return
        if self.x32:
            addr = self.map.to_mixer(addr)
            if addr is None: return
        try: self.sock.sendto(osc_msg(addr, *args), (self.ip, self.port))
        except OSError: pass

    def discover(self):
        for host in ('255.255.255.255', '<broadcast>'):
            for port in (XAIR_PORT, X32_PORT):
                try: self.sock.sendto(osc_msg('/xinfo'), (host, port))
                except OSError: pass
        if self.ip:   # пульт указан вручную — спросим на обоих портах
            for port in (XAIR_PORT, X32_PORT):
                try: self.sock.sendto(osc_msg('/xinfo'), (self.ip, port))
                except OSError: pass

    def status(self):
        found = [f for f in self.found.values() if time.time() - f['t'] < 30]
        return {'type': 'status', 'ip': self.ip, 'info': self.info, 'found': found, 'my': my_ips(), 'x32': self.x32, 'v': 3, 'show': show_on(),
                'online': bool(self.ip) and time.time() - self.last_rx < 12}

    async def broadcast(self, obj):
        msg = json.dumps(obj, ensure_ascii=False)
        for c in list(self.clients):
            if c.role != 'ctl' or not c.auth: continue       # артистам и непрошедшим код общие данные не идут
            try: await c.send_text(msg)
            except Exception: self.clients.discard(c)

    async def tell(self, ws, obj):
        try: await ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception: self.clients.discard(ws)

    async def udp_loop(self):
        br = self
        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, src):
                asyncio.ensure_future(br.handle_packet(data, src[0], src[1]))
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(Proto, sock=self.sock)

    async def handle_packet(self, data, src, sport=0):
        try: addr, args = osc_parse(data)
        except Exception: return
        if addr == '/xinfo':
            self.found[src] = {'ip': src, 'name': args[1] if len(args) > 1 else '', 'model': args[2] if len(args) > 2 else '', 't': time.time()}
            if not self.ip: self.ip = src
            if src == self.ip:
                model = str(args[2] if len(args) > 2 else '').upper()
                was = self.x32
                self.x32 = model.startswith('X32') or model.startswith('M32') or sport == X32_PORT
                self.port = X32_PORT if self.x32 else XAIR_PORT
                if self.x32 and not was: asyncio.ensure_future(self.x32_setup())
                self.info = {'ip': args[0] if args else src, 'name': args[1] if len(args) > 1 else '',
                             'model': args[2] if len(args) > 2 else '', 'fw': args[3] if len(args) > 3 else ''}
                fresh = time.time() - self.last_rx > 12
                self.last_rx = time.time()
                if fresh and was and self.x32: asyncio.ensure_future(self.x32_setup())   # пульт пропадал и вернулся
                if fresh: print('Пульт найден:', self.info.get('model'), self.info.get('name'), src)
                await self.broadcast(self.status())
            return
        if src != self.ip: return
        self.last_rx = time.time()
        if self.x32 and addr == '/meters/15':
            now = time.time()
            if now - self.meter_t.get(addr, 0) >= 0.045 and args and isinstance(args[0], (bytes, bytearray)):
                self.meter_t[addr] = now; v = x32_rta(args[0])
                if v: await self.broadcast({'type': 'm', 'id': '/meters/4', 'v': v})    # для страницы анализатор X32 и X Air выглядит одинаково
            return
        if self.x32 and addr.startswith('/meters/'):
            if args and isinstance(args[0], (bytes, bytearray)):
                await self.x32_meters(addr, x32_floats(args[0]))
            return
        if addr.startswith('/meters/'):
            now = time.time()
            if now - self.meter_t.get(addr, 0) < 0.045: return   # ~20 кадров/с хватит
            self.meter_t[addr] = now
            if args and isinstance(args[0], (bytes, bytearray)):
                await self.broadcast({'type': 'm', 'id': addr, 'v': meter_values(args[0])})
            return
        vals = [a if not isinstance(a, (bytes, bytearray)) else base64.b64encode(a).decode() for a in args]
        if self.x32 and vals: self.raw[addr] = vals[0]
        grabbed = self.grab is not None and addr in self.grab
        if grabbed and vals: self.grab[addr] = vals[0]
        for ua in (self.map.from_mixer(addr, args) if self.x32 else [addr]):
            self.rx[ua] = time.time()
            if grabbed and self.cache.get(ua) == vals: continue      # снимок читает тысячи значений — не гоняем то, что не изменилось
            self.cache[ua] = vals
            await self.broadcast({'type': 'p', 'a': ua, 'v': vals})

    async def x32_setup(self):
        print('Это X32 — включаю перевод адресов и считываю, что куда подключено (на пульте ничего не меняю)…')
        await self.x32_scan()

    async def x32_scan(self):
        """Прочитать схему пульта: только запросы без значений; потерянные ответы спрашиваем повторно."""
        if self.scanning or not self.ip or not self.x32: return
        self.scanning = True
        try:
            q = x32_queries(); self.raw = {}
            await self.broadcast({'type': 'scheme', 'busy': True})
            for rnd in range(4):
                left = [a for a in q if a not in self.raw]
                if not left: break
                for i, a in enumerate(left):
                    try: self.sock.sendto(osc_msg(a), (self.ip, self.port))
                    except OSError: pass
                    if i % 20 == 19: await asyncio.sleep(0.02)
                await asyncio.sleep(0.4)
            self.scheme = x32_scheme(self.raw, self.info)
            try:
                with open(os.path.join(HERE, 'shema.txt'), 'w', encoding='utf-8-sig') as f: f.write(scheme_text(self.scheme))
            except OSError: pass
            print('Схема пульта прочитана: %d из %d параметров. Посмотреть: http://localhost:%d/shema' % (self.scheme['total'] - self.scheme['miss'], self.scheme['total'], HTTP_PORT), flush=True)
            await self.broadcast({'type': 'scheme', 'm': self.scheme})
            await self.broadcast({'type': 'reget'})       # теперь известно, где усиление и эффекты, — планшет перечитает значения
        finally: self.scanning = False

    async def x32_meters(self, addr, v):
        now = time.time()
        if now - self.meter_t.get(addr, 0) < 0.045: return
        self.meter_t[addr] = now
        self.xm[addr] = v
        m0 = self.xm.get('/meters/0') or []; m2 = self.xm.get('/meters/2') or []
        g = lambda arr, i: arr[i] if i < len(arr) else -90.0
        if addr == '/meters/0' and m0:
            # X32 /meters/0: 32 входа, 8 aux, 8 возвратов FX, 16 шин, 6 матриц
            one = [g(m0, i) for i in range(16)] + [g(m0, 32), g(m0, 33)] + [g(m0, 40 + i) for i in range(8)] + [g(m0, 48 + i) for i in range(6)] + [-90.0] * 4
            more = [g(m0, 54 + i) for i in range(10)]      # шины 7–16
            lr = [g(m2, 22), g(m2, 23)] if len(m2) > 23 else [max(one[:16] + [-90.0])] * 2
            await self.broadcast({'type': 'm', 'id': '/meters/1', 'v': one + lr + [-90.0, -90.0] + more})
            await self.broadcast({'type': 'm', 'id': '/meters/2', 'v': [g(m0, i) for i in range(16)] + [g(m0, 32), g(m0, 33)]})

    async def keepalive(self):
        n = 0
        while True:
            if not self.ip or time.time() - self.last_rx > 12 or n % 5 == 0: self.discover()
            if self.ip:
                self.send('/xremote')
                self.send('/xinfo')
            if self.ip and self.x32:
                for mid in ('/meters/0', '/meters/2', '/meters/15'):
                    try: self.sock.sendto(osc_msg('/meters', mid), (self.ip, self.port))
                    except OSError: pass
            elif self.ip:
                self.send('/meters', '/meters/1')         # все каналы
                self.send('/meters', '/meters/2')         # все входы (до фейдера)
                self.send('/meters', '/meters/4')         # анализатор (RTA)
                self.send('/meters', '/meters/6')         # гейты и компрессоры
                self.send('/meters', '/meters/0', int(self.sel) - 1)  # выбранный канал
            n += 1
            if need_pin():
                for c in list(self.clients):
                    if c.role == 'ctl' and c.auth and not is_local(c.peer) and c.tok != pin_token(): c.auth = False; await self.tell(c, {'type': 'auth', 'ok': False, 'need': True})
            await self.broadcast(self.status())
            await asyncio.sleep(4)

    async def apply(self, ws, addr, vals, tags):
        v = []
        for i, x in enumerate(vals):
            tg = tags[i] if i < len(tags) else ''
            if tg == 'f': x = float(x)
            elif tg == 'i': x = int(round(float(x)))
            elif tg == 's': x = str(x)
            v.append(x)
        if self.x32 and self.map.to_mixer(addr) is None: return      # неизвестно, куда писать, — не пишем
        self.send(addr, *v)
        if v: self.cache[addr] = v
        await self.broadcast({'type': 'p', 'a': addr, 'v': v, 'from': id(ws)})
        if self.x32 and v:
            m = re.match(r'^/rtn/([1-4])/mix/(fader|on)$', addr)     # возврат эффекта — стерео: правую сторону ведём вместе с левой
            if m: self.sock.sendto(osc_msg('/fxrtn/%02d/mix/%s' % (2 * int(m.group(1)), m.group(2)), *v), (self.ip, self.port))
            xa = self.map.to_mixer(addr); self.raw[xa] = v[0]
            for ua in self.map.from_mixer(xa, v):                    # тот же параметр под другим именем (шина = посыл на эффект)
                if ua != addr: self.cache[ua] = v; await self.broadcast({'type': 'p', 'a': ua, 'v': v})

    def online(self): return bool(self.ip) and time.time() - self.last_rx < 12

    async def try_auth(self, ws, obj):
        n, until = FAILS.get(ws.peer, (0, 0)); now = time.time()
        if obj.get('token'): ok = hmac.compare_digest(str(obj['token']).encode(), pin_token().encode())
        elif now < until: await self.tell(ws, {'type': 'auth', 'ok': False, 'wait': int(until - now) + 1}); return
        else:
            ok = await asyncio.get_running_loop().run_in_executor(None, pin_ok, obj.get('pin', ''))
            if not ok: n += 1; FAILS[ws.peer] = (n, now + min(600, 30 * 2 ** (n - 5)) if n >= 5 else 0)
        if not ok: await self.tell(ws, {'type': 'auth', 'ok': False, 'old': bool(obj.get('token'))}); return
        FAILS.pop(ws.peer, None); ws.auth = True; ws.tok = pin_token()
        await self.tell(ws, {'type': 'auth', 'ok': True, 'token': ws.tok}); await hello(self, ws)

    # ---- микрофоны номера: команда программы «Просто Свет» ----
    async def do_mics(self, ws, obj):
        chs = lambda k: [int(n) for n in obj.get(k, []) if 1 <= int(n) <= 16]
        want = {'/ch/%02d/mix/on' % n: 0 for n in chs('close')}; want.update({'/ch/%02d/mix/on' % n: 1 for n in chs('open')})
        if not self.online(): await self.tell(ws, {'type': 'micsres', 'ok': False, 'err': 'микшер не на связи'}); return
        self.mics_n = n = getattr(self, 'mics_n', 0) + 1
        left = sorted(want, key=lambda a: -want[a])          # сначала открываем, потом закрываем
        for _ in range(3):
            for a in left: await self.apply(None, a, [want[a]], 'i')
            await asyncio.sleep(0.1); t0 = time.time()
            for a in left: self.send(a)                       # переспрашиваем пульт: дошло ли
            await asyncio.sleep(0.35)
            if self.mics_n != n: return                       # уже нажали следующий номер
            left = [a for a in left if self.rx.get(a, 0) < t0 or (self.cache.get(a) or [None])[0] != want[a]]
            if not left: break
        bad = ', '.join(str(int(a[4:6])) for a in left)
        print('Микрофоны номера: открыты %s, закрыты %s%s' % (chs('open') or '—', chs('close') or '—', '. НЕ ПОДТВЕРЖДЕНЫ: ' + bad if bad else ''), flush=True)
        await self.tell(ws, {'type': 'micsres', 'ok': not left, 'err': 'не подтвердились каналы ' + bad if bad else ''})

    def desk_state(self):
        m = load_json(META, {}); g = lambda a: (self.cache.get(a) or [None])[0]
        return {'type': 'desk', 'online': self.online(), 'model': self.info.get('model', ''),
                'ch': [{'name': m.get('/ch/%02d' % c) or g('/ch/%02d/config/name' % c) or '', 'on': g('/ch/%02d/mix/on' % c)} for c in range(1, 17)]}

    # ---- снимок всего пульта ----
    async def read_native(self, addrs, ws=None, what=''):
        self.grab = dict.fromkeys(addrs); total = len(addrs)
        try:
            for rnd in range(5):
                left = [a for a in addrs if self.grab[a] is None]
                if not left: break
                for i, a in enumerate(left):
                    try: self.sock.sendto(osc_msg(a), (self.ip, self.port))
                    except OSError: pass
                    if i % 10 == 9: await asyncio.sleep(0.01)
                    if ws and i % 400 == 399: await self.tell(ws, {'type': 'snapbusy', 't': what, 'p': round(100 * sum(1 for v in self.grab.values() if v is not None) / total)})
                await asyncio.sleep(0.35)
            return {a: v for a, v in self.grab.items() if v is not None}
        finally: self.grab = None

    def snap_list(self):
        out = []
        try: fs = sorted(os.listdir(SNAPS), reverse=True)
        except OSError: fs = []
        for f in fs:
            if f.endswith('.json'):
                d = load_json(os.path.join(SNAPS, f), None)
                if d: out.append({'id': f[:-5], 'name': d.get('name', ''), 'time': d.get('time', ''), 'n': len(d.get('v', {})), 'model': d.get('model', ''), 'auto': d.get('auto', False)})
        return {'type': 'snaps', 'list': out}

    def snap_store(self, name, vals, auto=False):
        os.makedirs(SNAPS, exist_ok=True); sid = time.strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2)
        save_json(os.path.join(SNAPS, sid + '.json'), {'name': name, 'time': time.strftime('%d.%m.%Y %H:%M'), 'model': self.info.get('model', ''), 'x32': self.x32, 'auto': auto, 'v': vals, 'meta': load_json(META, {})})
        if auto:
            for x in [x for x in self.snap_list()['list'] if x['auto']][8:]:
                try: os.remove(os.path.join(SNAPS, x['id'] + '.json'))
                except OSError: pass
        return sid

    def snap_titles(self, vals):
        meta = load_json(META, {}); g = lambda a: str(vals.get(a) or '').strip()
        kinds = {'ch': 'Канал', 'auxin': 'AUX-вход', 'fxrtn': 'Возврат эффекта', 'bus': 'Шина', 'mtx': 'Матрица', 'dca': 'DCA', 'fx': 'Эффект', 'rtn': 'Возврат эффекта', 'fxsend': 'Посыл на эффект'}
        def title(grp):
            if grp in ('/main/st', '/lr'): return 'Общий выход (зал)'
            if grp == '/main/m': return 'Центральный выход'
            if grp == '/config/mute': return 'Группы mute'
            if grp.startswith('/headamp/'):
                i = int(grp.split('/')[2]); c = next((c for c in range(1, 33) if self.raw.get('/-ha/%02d/index' % (c - 1)) == i), None) if self.x32 else i
                return 'Микрофонный вход канала %s' % c if c else 'Микрофонный вход %d' % (i + 1)
            k, n = grp.strip('/').split('/')[:2]; nm = meta.get('/ch/' + n if k == 'ch' else '/bus/%d' % int(n) if k == 'bus' else '-') or g(grp + '/config/name')
            return kinds.get(k, k) + ' ' + n.lstrip('0') + (' «%s»' % nm if nm else '')
        def bus(b):
            p = '/bus/%02d' % b if self.x32 else '/bus/%d' % b
            if not self.x32 and b > 6: return 'эффект %d' % (b - 6)
            return meta.get('/bus/%d' % b) or g(p + '/config/name') or 'шина %d' % b
        return title, bus

    async def snap_cmd(self, ws, t, obj):
        if t == 'snaps': await self.tell(ws, self.snap_list()); return
        sid = re.sub(r'[^0-9a-f-]', '', str(obj.get('id', ''))); path = os.path.join(SNAPS, sid + '.json')
        if t == 'snap_del':
            if sid and os.path.isfile(path): os.remove(path)
            await self.broadcast(self.snap_list()); return
        err = 'Пульт сейчас не на связи.' if not self.online() else 'Пульт ещё читается, подождите пару секунд.' if self.scanning or self.snapping else ''
        if err: await self.tell(ws, {'type': 'snaperr', 't': err}); return
        self.snapping = True
        try:
            if t == 'snap_save':
                q = snap_addrs(self.x32, self.raw); v = await self.read_native(q, ws, 'Читаю пульт')
                if len(v) < len(q) * .7 or time.time() - self.last_rx > 1.5: await self.tell(ws, {'type': 'snaperr', 't': 'Пульт ответил только на %d из %d вопросов — снимок не сохранён. Проверьте связь.' % (len(v), len(q))}); return
                self.snap_store(str(obj.get('name', '')).strip()[:40] or 'Снимок', v)
                await self.broadcast(self.snap_list()); await self.tell(ws, {'type': 'snapsaved', 'n': len(v), 'miss': len(q) - len(v)})
            elif t == 'snap_diff':
                d = load_json(path, None)
                if not d or bool(d.get('x32')) != self.x32: await self.tell(ws, {'type': 'snaperr', 't': 'Этот снимок сделан с другого пульта.' if d else 'Снимок не найден.'}); return
                cur = await self.read_native(list(d['v']), ws, 'Сравниваю')
                if time.time() - self.last_rx > 1.5: await self.tell(ws, {'type': 'snaperr', 't': 'Связь с пультом пропала во время чтения. Проверьте кабель и попробуйте ещё раз.'}); return
                title, bus = self.snap_titles(cur); G = {}
                for a, v in d['v'].items():
                    if a not in cur or snap_same(v, cur[a]): continue
                    grp, rest = snap_split(a); G.setdefault(grp, []).append([a, snap_label(rest, bus), snap_value(rest, cur[a], grp), snap_value(rest, v, grp)] if grp != '/config/mute' else [a, 'группа ' + rest[1:], snap_value(rest, cur[a], grp), snap_value(rest, v, grp)])
                miss = sum(1 for a in d['v'] if a not in cur)
                ws.pend = {'id': sid, 't': time.time(), 'name': d.get('name', ''), 'cur': cur, 'want': d['v'], 'g': {g: [x[0] for x in L] for g, L in G.items()}}
                await self.tell(ws, {'type': 'snapdiff', 'id': sid, 'name': d.get('name', ''), 'time': d.get('time', ''), 'miss': miss,
                                     'groups': [{'g': g, 't': title(g), 'risk': g.startswith('/headamp/'), 'main': g in ('/main/st', '/lr'), 'items': [x[1:] for x in L]} for g, L in G.items()]})
            elif t == 'snap_apply':
                p = getattr(ws, 'pend', None)
                if not p or p['id'] != sid or time.time() - p['t'] > 900: await self.tell(ws, {'type': 'snaperr', 't': 'Сравнение устарело. Откройте снимок ещё раз.'}); return
                todo = [a for g in obj.get('groups', []) for a in p['g'].get(g, [])]
                if not todo: await self.tell(ws, {'type': 'snaperr', 't': 'Ничего не выбрано.'}); return
                back = self.snap_store('До возврата «%s»' % p['name'], p['cur'], auto=True)     # чтобы можно было вернуть как было
                mute = lambda a: bool(re.search(r'^/(?!config).*(?<!eq)(?<!gate)(?<!dyn)(?<!filter)(?<!insert)(?<!delay)/on$', a))
                order = lambda a: 0 if mute(a) and not p['want'][a] else 1 if re.search(r'^/fx/\d/type$', a) else 3 if mute(a) else 2   # сначала глушим, в конце открываем
                todo.sort(key=order); last = 0
                for i, a in enumerate(todo):
                    if order(a) == 2 and last == 1: await asyncio.sleep(0.3)      # эффект успевает смениться
                    last = order(a); self.sock.sendto(osc_msg(a, p['want'][a]), (self.ip, self.port))
                    if i % 10 == 9: await asyncio.sleep(0.012)
                await asyncio.sleep(0.2)
                for _ in range(2):
                    got = await self.read_native(todo); bad = [a for a in todo if a not in got or not snap_same(got[a], p['want'][a])]
                    if not bad: break
                    for i, a in enumerate(bad):
                        self.sock.sendto(osc_msg(a, p['want'][a]), (self.ip, self.port))
                        if i % 10 == 9: await asyncio.sleep(0.012)
                    await asyncio.sleep(0.15)
                ws.pend = None; title, bus = self.snap_titles(p['cur'])
                print('Снимок «%s» возвращён: %d значений, не принято %d' % (p['name'], len(todo) - len(bad), len(bad)), flush=True)
                await self.tell(ws, {'type': 'snapdone', 'n': len(todo) - len(bad), 'back': back, 'bad': [title(snap_split(a)[0]) + ': ' + snap_label(snap_split(a)[1], bus) for a in bad[:12]], 'nbad': len(bad)})
                await self.broadcast(self.snap_list()); await self.broadcast({'type': 'reget'})
        finally: self.snapping = False

    # ---- личный монитор: артист видит и меняет только свою шину ----
    def send_addr(self, c, b): return ('/ch/%02d/bus/%02d/level' if self.x32 else '/ch/%02d/mix/%02d/level') % (c, b)
    def mon_list(self): return {'type': 'mons', 'list': [dict(m, key=k, on=sum(1 for c in self.clients if c.role == 'me' and c.key == k)) for k, m in self.mons.items()]}
    async def mon_cmd(self, ws, t, obj):
        if t == 'mon_add':
            b = int(obj.get('bus', 0))
            if 1 <= b <= (16 if self.x32 else 6):
                self.mons[secrets.token_urlsafe(6)] = {'bus': b, 'name': str(obj.get('name', ''))[:30] or 'Монитор %d' % b, 'max': max(.3, min(1.0, float(obj.get('max', .75))))}
        elif t == 'mon_del':
            k = str(obj.get('key', '')); self.mons.pop(k, None)
            for c in [c for c in self.clients if c.role == 'me' and c.key == k]:
                await self.tell(c, {'type': 'gone'}); c.w.close()
        if t != 'mons': save_json(MONS, self.mons)
        await self.broadcast(self.mon_list())
    def me_state(self, ws):
        m = self.mons.get(ws.key)
        if not m: return {'type': 'gone'}
        g = lambda a, d=None: (self.cache.get(a) or [d])[0]; meta = load_json(META, {}); b = m['bus']; ch = []
        for c in range(1, 17):
            x = self.scheme['ch'][c - 1] if self.scheme else None; nm = meta.get('/ch/%02d' % c) or g('/ch/%02d/config/name' % c) or ''; v = g(self.send_addr(c, b))
            if v is None or not (nm or v > .02) or x and x['si'] == 0: continue
            on = g('/ch/%02d/bus/%02d/on' % (c, b), 1) if self.x32 else 1
            ch.append({'n': c, 'name': nm or 'Канал %d' % c, 'v': round(v, 4), 'on': bool(on) and g('/ch/%02d/mix/on' % c, 1) != 0})
        return {'type': 'me', 'name': m['name'], 'max': m['max'], 'online': self.online(), 'bus': {'v': g('/bus/%d/mix/fader' % b), 'on': g('/bus/%d/mix/on' % b, 1)}, 'ch': ch}
    async def me_msg(self, ws, obj):
        m = self.mons.get(ws.key)
        if not m or obj.get('type') != 'set' or not self.online(): return
        n = int(obj.get('n', -1)); v = max(0.0, min(float(m['max']), float(obj.get('v', 0))))
        if v != v: return
        if n == 0: a = '/bus/%d/mix/fader' % m['bus']
        elif 1 <= n <= 16: a = self.send_addr(n, m['bus'])
        else: return
        await self.apply(ws, a, [v], 'f')
    async def small_push(self):
        """раз в 150 мс — изменения артистам, раз в секунду — программе «Просто Свет»"""
        n = 0
        while True:
            await asyncio.sleep(0.15); n += 1
            for c in list(self.clients):
                try:
                    if c.role == 'me': st = self.me_state(c)
                    elif c.role == 'desk' and n % 6 == 0: st = self.desk_state()
                    else: continue
                    js = json.dumps(st, ensure_ascii=False)
                    if js != c.last: c.last = js; await c.send_text(js)
                except Exception: self.clients.discard(c)

    async def on_client_msg(self, ws, obj):
        t = obj.get('type')
        if ws.role == 'me': await self.me_msg(ws, obj); return
        if ws.role == 'desk':
            if t == 'mics': asyncio.ensure_future(self.do_mics(ws, obj))
            return
        if t == 'auth': await self.try_auth(ws, obj); return
        if not ws.auth: return
        if t.startswith('snap'): asyncio.ensure_future(self.snap_cmd(ws, t, obj)); return
        if t in ('mons', 'mon_add', 'mon_del'): await self.mon_cmd(ws, t, obj); return
        if t == 'set':                       # {type:set, a:'/ch/01/mix/fader', v:[0.75], t:'f'}
            await self.apply(ws, obj['a'], obj.get('v', []), obj.get('t', ''))
        elif t == 'setmany':                 # {type:setmany, list:[[адрес, значение, тип], ...]}
            for i, (a, v, tg) in enumerate(obj.get('list', [])):
                await self.apply(ws, a, [v], tg)
                if i % 25 == 24: await asyncio.sleep(0.02)
        elif t == 'get':                     # {type:get, list:[адреса]}
            for i, a in enumerate(obj.get('list', [])):
                self.send(a)
                if i % 40 == 39: await asyncio.sleep(0.02)
        elif t == 'sel':
            self.sel = int(obj.get('ch', 1))
            if not self.x32: self.send('/meters', '/meters/0', self.sel - 1)
        elif t == 'scheme': asyncio.ensure_future(self.x32_scan())
        elif t == 'scan':
            self.found = {}; self.discover(); await asyncio.sleep(1.0); await self.broadcast(self.status())
        elif t == 'ip':
            self.ip = obj.get('ip') or None; self.info = {}; self.last_rx = 0
            self.x32 = False; self.map = X32Map(); self.scheme = None; self.cache = {}
            if self.ip: self.send('/xinfo')
            else: self.discover()
            await self.broadcast(self.status())
        elif t == 'meta':                    # русские имена каналов — общие для всех планшетов
            m = load_json(META, {}); k = obj.get('k'); v = obj.get('v')
            if v: m[k] = v
            else: m.pop(k, None)
            save_json(META, m); await self.broadcast({'type': 'meta', 'k': k, 'v': v})
        elif t == 'presets':
            await ws.send_text(json.dumps({'type': 'presets', 'list': load_presets()}, ensure_ascii=False))
        elif t == 'preset_save':
            pr = load_presets(); pr = [p for p in pr if p.get('name') != obj['name']]
            pr.append({'name': obj['name'], 'time': time.strftime('%d.%m %H:%M'), 'data': obj['data']})
            save_presets(pr); await self.broadcast({'type': 'presets', 'list': pr})
        elif t == 'preset_delete':
            pr = [p for p in load_presets() if p.get('name') != obj['name']]
            save_presets(pr); await self.broadcast({'type': 'presets', 'list': pr})

async def hello(br, ws):
    await ws.send_text(json.dumps(dict(br.status(), you=id(ws)), ensure_ascii=False))
    await ws.send_text(json.dumps({'type': 'metaall', 'm': load_json(META, {})}, ensure_ascii=False))
    if br.scheme: await ws.send_text(json.dumps({'type': 'scheme', 'm': br.scheme}, ensure_ascii=False))
    if br.cache: await ws.send_text(json.dumps({'type': 'cache', 'p': br.cache}, ensure_ascii=False))

def load_json(path, dflt):
    try:
        with open(path, encoding='utf-8') as f: return json.load(f)
    except Exception: return dflt

def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)

def load_presets():
    try:
        with open(PRESETS, encoding='utf-8') as f: return json.load(f)
    except Exception: return []

def save_presets(pr):
    tmp = PRESETS + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(pr, f, ensure_ascii=False)
    os.replace(tmp, PRESETS)

# ---------------- HTTP + WebSocket (без сторонних библиотек) ----------------
class WS:
    role, key, auth, last, peer, tok = 'ctl', '', True, '', '?', ''
    def __init__(self, r, w): self.r, self.w = r, w; self.lock = asyncio.Lock()
    async def send_text(self, s):
        b = s.encode('utf-8'); n = len(b)
        hdr = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack('>H', n) if n < 65536 else bytes([127]) + struct.pack('>Q', n))
        async with self.lock:
            self.w.write(hdr + b); await self.w.drain()
    async def recv(self):
        h = await self.r.readexactly(2); op = h[0] & 15; n = h[1] & 127
        if n == 126: n = struct.unpack('>H', await self.r.readexactly(2))[0]
        elif n == 127: n = struct.unpack('>Q', await self.r.readexactly(8))[0]
        if n > 8 * 1024 * 1024: raise ConnectionError
        mask = await self.r.readexactly(4) if h[1] & 128 else b'\0\0\0\0'
        data = bytearray(await self.r.readexactly(n))
        for i in range(n): data[i] ^= mask[i % 4]
        return op, bytes(data)

async def handle(reader, writer, br):
    try:
        req = await reader.readuntil(b'\r\n\r\n')
    except Exception:
        writer.close(); return
    lines = req.decode('latin-1').split('\r\n'); method, path, _ = (lines[0].split(' ') + ['', '', ''])[:3]
    hdr = {l.split(':', 1)[0].strip().lower(): l.split(':', 1)[1].strip() for l in lines[1:] if ':' in l}
    if hdr.get('upgrade', '').lower() == 'websocket':
        acc = base64.b64encode(hashlib.sha1((hdr['sec-websocket-key'] + WS_MAGIC).encode()).digest()).decode()
        writer.write(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                      'Sec-WebSocket-Accept: %s\r\n\r\n' % acc).encode()); await writer.drain()
        ws = WS(reader, writer); ws.peer = (writer.get_extra_info('peername') or ('?',))[0]
        q = dict(x.split('=', 1) for x in path.partition('?')[2].split('&') if '=' in x)
        if q.get('role') == 'desk':
            if not desk_allowed(ws.peer, hdr.get('origin', '')): writer.close(); return
            ws.role = 'desk'
        elif 'me' in q:
            ws.role = 'me'; ws.key = q['me']
            if ws.key not in br.mons:
                await ws.send_text('{"type":"gone"}'); writer.close(); return
        else: ws.auth = not need_pin() or is_local(ws.peer)
        br.clients.add(ws)
        try:
            if ws.role == 'ctl':
                if ws.auth: await hello(br, ws)
                else: await ws.send_text(json.dumps({'type': 'auth', 'ok': False, 'need': True}))
            elif ws.role == 'desk': await ws.send_text(json.dumps(br.status(), ensure_ascii=False))
            else:
                b = br.mons[ws.key]['bus']; br.send('/bus/%d/mix/fader' % b); br.send('/bus/%d/mix/on' % b)
                for c in range(1, 17): br.send(br.send_addr(c, b)); br.send('/ch/%02d/config/name' % c); br.send('/ch/%02d/mix/on' % c)
                if br.x32:
                    for c in range(1, 17): br.send('/ch/%02d/bus/%02d/on' % (c, b))
                await br.broadcast(br.mon_list())
            while True:
                op, data = await ws.recv()
                if op == 8: break
                if op == 9: continue
                if op == 1:
                    try: await br.on_client_msg(ws, json.loads(data))
                    except Exception as e: print('Ошибка команды:', e)
        except (asyncio.IncompleteReadError, ConnectionError): pass
        finally:
            br.clients.discard(ws); writer.close()
            if ws.role == 'me': await br.broadcast(br.mon_list())
        return
    p = path.split('?')[0]
    if p == '/ver':   # версия страницы — планшет перезагружает её, когда она обновилась
        try:
            with open(os.path.join(HERE, 'index.html'), 'rb') as fh: v = hashlib.sha1(fh.read()).hexdigest()[:10]
        except OSError: v = '0'
        b = json.dumps({'v': v, 'show': show_on()}).encode()
        writer.write(('HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nAccess-Control-Allow-Origin: *\r\nCache-Control: no-store\r\nContent-Length: %d\r\n\r\n' % len(b)).encode() + b)
        try: await writer.drain()
        except Exception: pass
        writer.close(); return
    if p in ('/shema', '/shema.txt'):
        b = (scheme_text(br.scheme) if br.scheme else 'Схемы пока нет: пульт X32 не найден или ещё не прочитан.').encode('utf-8')
        writer.write(('HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: %d\r\n\r\n' % len(b)).encode() + b)
        try: await writer.drain()
        except Exception: pass
        writer.close(); return
    if p == '/me':
        b = ME_PAGE.encode('utf-8')
        writer.write(('HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: %d\r\n\r\n' % len(b)).encode() + b)
        try: await writer.drain()
        except Exception: pass
        writer.close(); return
    if p in ('/', ''): p = '/index.html'
    if p != '/index.html': p = '/-'          # наружу отдаём только страницу: рядом лежат ключи личных мониторов и снимки
    f = os.path.normpath(os.path.join(HERE, p.lstrip('/')))
    if not f.startswith(HERE) or not os.path.isfile(f):
        writer.write(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n')
    else:
        with open(f, 'rb') as fh: body = fh.read()
        ct = mimetypes.guess_type(f)[0] or 'application/octet-stream'
        if ct.startswith('text/') or ct.endswith('json') or ct.endswith('javascript'): ct += '; charset=utf-8'
        writer.write(('HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\nCache-Control: no-cache\r\n\r\n' % (ct, len(body))).encode() + body)
    try: await writer.drain()
    except Exception: pass
    writer.close()

def my_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('10.255.255.255', 1)); ips.add(s.getsockname()[0]); s.close()
    except Exception: pass
    try:
        for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET): ips.add(i[4][0])
    except Exception: pass
    return sorted(i for i in ips if not i.startswith('127.'))

ME_PAGE = r"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#101114"><title>Мой монитор</title><style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}body{margin:0;background:#101114;color:#ecebe6;font:16px/1.35 system-ui,-apple-system,sans-serif;-webkit-user-select:none;user-select:none;padding:max(16px,env(safe-area-inset-top)) 16px max(24px,env(safe-area-inset-bottom))}
main{max-width:560px;margin:auto}h1{font-size:24px;margin:0 0 4px}.s{color:#a6a6ae;font-size:14px;margin:0 0 18px}.st{padding:10px 14px;border-radius:12px;background:#3a1714;color:#ffc4ba;margin-bottom:14px}.st[hidden]{display:none}
.r{margin-bottom:12px}.t{display:flex;justify-content:space-between;margin-bottom:5px;font-weight:600}.t span{color:#a6a6ae;font-weight:500;font-variant-numeric:tabular-nums}
.b{height:56px;border-radius:14px;background:#1b1d22;border:1px solid #2c2e35;position:relative;overflow:hidden;touch-action:pan-y}.b i{position:absolute;inset:0 auto 0 0;background:#2f6a4a}.b b{position:absolute;top:8px;bottom:8px;width:5px;border-radius:3px;background:#dff5e7;margin-left:-12px}
.m .b{height:68px}.m .b i{background:#8a6223}.off{opacity:.45}h2{font-size:15px;color:#a6a6ae;font-weight:600;margin:24px 0 10px}</style></head><body><main><h1 id="n">Мой монитор</h1><p class="s">Меняется только то, что слышите вы. В зале ничего не изменится. Ведите пальцем вправо — громче, влево — тише.</p><div class="st" id="st">Подключаюсь…</div><div class="m" id="m"></div><h2 id="h" hidden>Кого слышно</h2><div id="c"></div></main><script>
var $=function(i){return document.getElementById(i)},K=(location.search.match(/[?&]k=([^&]+)/)||[])[1]||'',ws,S=null,R={},gone=0;
function db(f){if(f<=0)return '−∞';var d=f>=.5?f*40-30:f>=.25?f*80-50:f>=.0625?f*160-70:f*480-90;return (d>0?'+':d<0?'−':'')+Math.abs(d).toFixed(0)+' дБ'}
function say(t){$('st').textContent=t;$('st').hidden=!t}
function conn(){ws=new WebSocket('ws://'+location.host+'/ws?me='+encodeURIComponent(K));ws.onmessage=function(e){var m=JSON.parse(e.data);if(m.type==='gone'){gone=1;say('Эта ссылка больше не работает. Попросите у звукорежиссёра новую.');$('m').innerHTML=$('c').innerHTML='';$('h').hidden=true;return}if(m.type==='me'){S=m;draw()}};
ws.onclose=function(){if(!gone){say('Связь пропала, подключаюсь снова…');setTimeout(conn,1500)}}}
function row(id,box){if(R[id])return R[id];var d=document.createElement('div');d.className='r';d.innerHTML='<div class="t"><b></b><span></span></div><div class="b"><i></i><b></b></div>';box.appendChild(d);
 var o={d:d,n:d.querySelector('.t b'),v:d.querySelector('.t span'),b:d.querySelector('.b'),i:d.querySelector('.b i'),k:d.querySelector('.b b'),val:0,hold:0};R[id]=o;var p=null,x0,v0,on=0,t=0;
 function put(v){o.val=v;show(o)}function tx(f){var n=Date.now();if(!f&&n-t<50)return;t=n;o.hold=n;if(ws.readyState===1)ws.send(JSON.stringify({type:'set',n:+id,v:o.val}))}
 o.b.addEventListener('pointerdown',function(e){p=e.pointerId;x0=e.clientX;v0=o.val;on=0});
 o.b.addEventListener('pointermove',function(e){if(e.pointerId!==p)return;var dx=e.clientX-x0;if(!on){if(Math.abs(dx)<8)return;on=1;try{o.b.setPointerCapture(p)}catch(_){}x0=e.clientX;dx=0}put(Math.max(0,Math.min(S.max,v0+dx/o.b.clientWidth*S.max)));tx()});
 function up(e){if(e.pointerId!==p)return;p=null;if(on)tx(1);on=0}o.b.addEventListener('pointerup',up);o.b.addEventListener('pointercancel',up);return o}
function show(o){var w=Math.min(100,o.val/S.max*100);o.i.style.width=w+'%';o.k.style.left=Math.max(6,w)+'%';o.v.textContent=o.dis||db(o.val)}
function draw(){$('n').textContent=S.name;say(S.online?(S.bus.on===0?'Ваш монитор сейчас выключен на пульте.':''):'Пульт звука не отвечает.');
 var n=Date.now(),a=row(0,$('m'));a.n.textContent='Весь мой монитор';if(n-a.hold>700){a.val=S.bus.v||0;show(a)}
 var seen={0:1};S.ch.forEach(function(c){seen[c.n]=1;var o=row(c.n,$('c'));o.n.textContent=c.name;o.dis=c.on?'':'выключен';o.d.className='r'+(c.on?'':' off');if(n-o.hold>700)o.val=c.v;show(o)});
 for(var k in R)if(!seen[k]){R[k].d.remove();delete R[k]}$('h').hidden=!S.ch.length}
document.addEventListener('visibilitychange',function(){if(!document.hidden&&!gone&&(!ws||ws.readyState>1))conn()});conn()</script></body></html>"""

async def main():
    ip = sys.argv[1] if len(sys.argv) > 1 else None
    br = Bridge(ip)
    srv = await asyncio.start_server(lambda r, w: handle(r, w, br), '0.0.0.0', HTTP_PORT)
    print('=' * 60)
    print(' Пульт XR — мост запущен. Не закрывайте это окно.')
    print(' Откройте на планшете (в той же сети Wi-Fi):')
    for a in my_ips() or ['<адрес этого компьютера>']:
        print('     http://%s:%d' % (a, HTTP_PORT))
    print(' На этом компьютере:  http://localhost:%d' % HTTP_PORT)
    print(' Пульт: ' + (ip or 'ищу в сети автоматически…'))
    print('=' * 60)
    asyncio.create_task(br.udp_loop()); asyncio.create_task(br.keepalive()); asyncio.create_task(br.small_push())
    async with srv: await srv.serve_forever()

if __name__ == '__main__':
    try: asyncio.run(main())
    except KeyboardInterrupt: pass
