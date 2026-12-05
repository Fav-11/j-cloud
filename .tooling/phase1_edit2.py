# Phase 1 round 2: fix EOLs from round 1, add remaining imports and
# timeouts. Statement scan-based, no regex, no backslash literals.
APP = 'C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/'
API = APP + 'services/api_service.dart'
ONL = APP + 'services/online_service.dart'

def load(p):
    return open(p, 'rb').read().decode('utf-8')

def save(p, s):
    open(p, 'wb').write(s.encode('utf-8'))

CR, NL, TAB = chr(13), chr(10), chr(9)
CRLF = CR + NL
WS = ' ' + TAB + CR + NL
VERBS = ['get', 'post', 'put', 'patch', 'delete', 'head']

api = load(API)
onl = load(ONL)
fail, ok = [], []

def req(s, old, new, desc, expect=1):
    n = s.count(old)
    if n != expect:
        fail.append('%s: found %d, expected %d' % (desc, n, expect))
        return s
    ok.append(desc)
    return s.replace(old, new)

print('api CR chars:', api.count(CR), '| onl CR chars:', onl.count(CR))

# ---------- 1) normalize round-1 inserts (they used CRLF inside an LF file)
GET_LINES = [
    '  /// One shared HTTP client (Phase 1 / F1): see lib/services/http_pool.dart.',
    '  /// Carries no default headers and no identity of its own - authorization',
    '  /// stays per-request, and idle sockets are keyed per host:port origin,',
    '  /// so nothing here changes which token reaches which server.',
    '  static http.Client get _pooled => HttpPool.client;',
    '',
]
GET_ONL_LINES = [
    '  /// One shared HTTP client (Phase 1 / F1): see lib/services/http_pool.dart.',
    '  /// Carries no default headers; Authorization stays per-request.',
    '  static http.Client get _pooled => HttpPool.client;',
    '',
]
HELP_LINES = [
    '  static void _clearImageCache() {',
    '    try {',
    '      PaintingBinding.instance.imageCache.clear();',
    '      PaintingBinding.instance.imageCache.clearLiveImages();',
    '    } catch (_) {',
    '      // Background isolates have no PaintingBinding; never fail',
    '      // credential teardown over image-cache housekeeping.',
    '    }',
    '  }',
    '',
]
GETTER_API_CR = CRLF.join(GET_LINES)
GETTER_API_LF = NL.join(GET_LINES)
GETTER_ONL_CR = CRLF.join(GET_ONL_LINES)
GETTER_ONL_LF = NL.join(GET_ONL_LINES)
HELPER_CR = CRLF.join(HELP_LINES)
HELPER_LF = NL.join(HELP_LINES)

api = req(api, GETTER_API_CR, GETTER_API_LF, 'api getter eol')
api = req(api, HELPER_CR, HELPER_LF, 'helper eol')
onl = req(onl, GETTER_ONL_CR, GETTER_ONL_LF, 'online getter eol')

# ---------- 2) imports (fragment anchors, no EOL) ----------
api = req(api, "import 'laptop_trust.dart';",
    "import 'laptop_trust.dart';" + NL +
    "import 'http_pool.dart';", 'api http_pool import')
api = req(api, "import 'package:flutter/foundation.dart';",
    "import 'package:flutter/foundation.dart';" + NL +
    "import 'package:flutter/painting.dart';", 'api painting import')
onl = req(onl, "import 'api_service.dart';",
    "import 'api_service.dart';" + NL +
    "import 'http_pool.dart';", 'online http_pool import')

# ---------- 3) auto-add timeouts to remaining unbounded statements ----------
def add_timeouts(src, expr, tag):
    token = 'await _pooled.'
    finds = []
    pos = 0
    n = len(src)
    while True:
        j = src.find(token, pos)
        if j < 0:
            break
        finds.append(j)
        pos = j + len(token)
    added = 0
    for j in sorted(finds, reverse=True):
        vstart = j + len(token)
        e = vstart
        while e < n and (src[e].isalnum() or src[e] == '_'):
            e += 1
        word = src[vstart:e]
        if word not in VERBS:
            continue
        p = e
        while p < n and src[p] in WS:
            p += 1
        if p >= n or src[p] != '(':
            continue
        i = p
        depth = 0
        in_str = None
        while i < n:
            c = src[i]
            if in_str is not None:
                if c == chr(92):
                    i += 2
                    continue
                if c == in_str:
                    in_str = None
                i += 1
                continue
            if c == "'" or c == '"':
                in_str = c
                i += 1
                continue
            if c == '(' or c == '[' or c == '{':
                depth += 1
            elif c == ')' or c == ']' or c == '}':
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1
        if depth != 0:
            fail.append(tag + ': unbalanced at %d' % j)
            continue
        while i < n and src[i] in WS:
            i += 1
        if i >= n or src[i] != ';':
            continue          # already chained (.timeout etc.) - leave alone
        if '.timeout(' in src[p:i]:
            continue          # defensive: never double-cap
        src = src[:i] + expr + src[i:]
        added += 1
    ok.append('%s: +timeout %d statements' % (tag, added))
    return src

api = add_timeouts(api, '.timeout(const Duration(seconds: 15))', 'api timeouts')
onl = add_timeouts(onl, '.timeout(_typedTimeout)', 'online timeouts')

# ---------- 4) streamed sends ----------
api = req(api, 'final response = await client.send(request);',
    'final response = await client.send(request)'
    '.timeout(const Duration(seconds: 30));',
    'download send timeout')
HAS_UPLOAD_TIMEOUT = ('.send(request)' + CRLF +
                      '            .timeout(const Duration(seconds: 30));') in api
if HAS_UPLOAD_TIMEOUT:
    ok.append('upload send timeout (already from round 1)')
else:
    fail.append('upload send timeout missing')

# ---------- 5) teardown: clearSession ----------
KEY_CS = '_remoteAddress = null;'
if api.count(KEY_CS) != 1:
    fail.append('clearSession anchor count %d' % api.count(KEY_CS))
else:
    j = api.find(KEY_CS)
    e1 = j + len(KEY_CS)
    k1 = api.find(NL, e1)
    k2 = api.find(NL, k1 + 1)
    eol = CRLF if api[k1 - 1] == CR else NL
    block = (
        eol +
        "    // Phase 1: no pooled socket may outlive the session it was" + eol +
        "    // opened under, and no preview image fetched under it should" + eol +
        "    // either (PERFORMANCE_REVIEW 8.4 / 8.5.5)." + eol +
        "    HttpPool.invalidate();" + eol +
        "    _clearImageCache();"
    )
    point = k2 + 1
    api = api[:point] + block + api[point:]
    ok.append('clearSession teardown')

# ---------- 6) teardown: _handleUnauthorized ----------
keyHU = '_handleUnauthorized() async {'
jd = api.find(keyHU)
d = api.find('_deleteSecure(_secureLocalToken);', jd)
kd = api.find(NL, d)
eol = CRLF if api[kd - 1] == CR else NL
block = (
    eol +
    "    // The laptop token is gone; forget previews cached under it (8.4)." + eol +
    "    _clearImageCache();"
)
api = api[:kd + 1] + block + api[kd + 1:]
ok.append('_handleUnauthorized cache clear')

# ---------- 7) teardown: pairing success ----------
KEY_P = "_connectionMode = 'local';"
if api.count(KEY_P) != 1:
    fail.append('pairing anchor count %d' % api.count(KEY_P))
else:
    jp = api.find(KEY_P)
    kp = api.find(NL, jp)
    eol = CRLF if api[kp - 1] == CR else NL
    block = (
        eol +
        "        // A fresh pin and a fresh session: sockets pooled under the" + eol +
        "        // old identity or the old laptop token must never be reused" + eol +
        "        // (8.5.5)." + eol +
        "        HttpPool.invalidate();"
    )
    api = api[:kp + 1] + block + api[kp + 1:]
    ok.append('pairing invalidate')

# ---------- write + self-check ----------
save(API, api)
save(ONL, onl)

def unbounded_count(src):
    token = 'await _pooled.'
    cnt = 0
    pos = 0
    n = len(src)
    while True:
        j = src.find(token, pos)
        if j < 0:
            break
        pos = j + len(token)
        p = j + len(token)
        while p < n and src[p] != '(':
            p += 1
        if p >= n:
            continue
        i = p
        depth = 0
        while i < n:
            c = src[i]
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1
        while i < n and src[i] in WS:
            i += 1
        if i < n and src[i] == ';' and '.timeout(' not in src[p:i]:
            cnt += 1
    return cnt

print('unbounded remaining: api %d online %d'
      % (unbounded_count(api), unbounded_count(onl)))
print('OK steps: %d' % len(ok))
for s in ok:
    print('  + ' + s)
print('FAILURES: %s' % (fail if fail else 'none'))
