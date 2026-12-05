# Phase 1 edit script (F1+F2) - run once, verify, then delete.
# No backslash literals, no regex: backslash is chr(92) only where needed.
APP = 'C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/'
API = APP + 'services/api_service.dart'
ONL = APP + 'services/online_service.dart'

def load(p):
    return open(p, 'rb').read().decode('utf-8')

def save(p, s):
    open(p, 'wb').write(s.encode('utf-8'))

CR, NL, BS, TAB = (chr(13), chr(10), chr(92), chr(9))
CRLF = CR + NL
WS = ' ' + TAB + CR + NL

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

# ------------------------------------------------ imports
api = req(api,
    "import 'package:flutter/foundation.dart';" + CRLF,
    "import 'package:flutter/foundation.dart';" + CRLF +
    "import 'package:flutter/painting.dart';" + CRLF,
    'api painting import')
api = req(api,
    "import 'relay_service.dart';" + CRLF,
    "import 'relay_service.dart';" + CRLF +
    "import 'http_pool.dart';" + CRLF,
    'api http_pool import')
onl = req(onl,
    "import 'api_service.dart';" + CRLF,
    "import 'api_service.dart';" + CRLF +
    "import 'http_pool.dart';" + CRLF,
    'online http_pool import')

# ------------------------------------------------ _pooled getters
GET_API = [
    '  /// One shared HTTP client (Phase 1 / F1): see lib/services/http_pool.dart.',
    '  /// Carries no default headers and no identity of its own - authorization',
    '  /// stays per-request, and idle sockets are keyed per host:port origin,',
    '  /// so nothing here changes which token reaches which server.',
    '  static http.Client get _pooled => HttpPool.client;',
    '',
]
GET_ONL = [
    '  /// One shared HTTP client (Phase 1 / F1): see lib/services/http_pool.dart.',
    '  /// Carries no default headers; Authorization stays per-request.',
    '  static http.Client get _pooled => HttpPool.client;',
    '',
]
getter_api = CRLF.join(GET_API) + CRLF
getter_onl = CRLF.join(GET_ONL) + CRLF
api = req(api,
    '  static Map<String, String> _authHeaders() {',
    getter_api + '  static Map<String, String> _authHeaders() {',
    'api _pooled getter')
onl = req(onl,
    '  static Map<String, String> _headers(String? token) {',
    getter_onl + '  static Map<String, String> _headers(String? token) {',
    'online _pooled getter')

# ------------------------------------------------ pool rename (char scan)
VERBS = ['get', 'post', 'put', 'patch', 'delete', 'head']

def poolify(src):
    out = []
    i = 0
    replaced = 0
    n = len(src)
    while True:
        j = src.find('http', i)
        if j < 0:
            out.append(src[i:])
            break
        out.append(src[i:j])
        k = j + 4
        while k < n and src[k] in WS:
            k += 1
        if k >= n or src[k] != '.':
            out.append('http')
            i = j + 4
            continue
        m = k + 1
        while m < n and src[m] in WS:
            m += 1
        e = m
        while e < n and (src[e].isalnum() or src[e] == '_'):
            e += 1
        word = src[m:e]
        p = e
        while p < n and src[p] in WS:
            p += 1
        if word in VERBS and p < n and src[p] == '(':
            out.append('_pooled')
            out.append(src[k:e])
            out.append('(')
            replaced += 1
            i = p + 1
        else:
            out.append('http')
            i = j + 4
    return ''.join(out), replaced

api, n1 = poolify(api)
onl, n2 = poolify(onl)
print('pool rename: api %d online %d' % (n1, n2))
if n1 != 39:
    fail.append('pool rename api count %d' % n1)
if n2 != 19:
    fail.append('pool rename online count %d' % n2)

# ------------------------------------------------ timeout insertion
def insert_timeout(src, line_no, verb, expr, tag):
    lines = src.split(NL)
    li = line_no - 1
    if li >= len(lines):
        fail.append(tag + ': line out of range')
        return src
    key = '_pooled.' + verb + '('
    p = lines[li].find(key)
    if p < 0:
        fail.append(tag + ': key absent on line %d' % line_no)
        return src
    abs_paren = sum(len(l) + 1 for l in lines[:li]) + p + len(key) - 1
    n = len(src)
    i = abs_paren
    depth = 0
    in_str = None
    while i < n:
        c = src[i]
        if in_str is not None:
            if c == BS:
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
        fail.append(tag + ': unbalanced scan')
        return src
    while i < n and src[i] in WS:
        i += 1
    if i >= n or src[i] != ';':
        fail.append(tag + ': terminator %r' % (src[i:i + 3],))
        return src
    ok.append(tag)
    return src[:i] + expr + src[i:]

API_SITES = [
    (519, 'get'), (1338, 'post'), (1914, 'post'), (2087, 'post'),
    (2316, 'get'), (2403, 'get'), (2892, 'get'), (3048, 'post'),
    (3094, 'get'), (3237, 'get'), (3569, 'post'), (3627, 'post'),
    (3663, 'delete'), (3709, 'get'), (3775, 'delete'), (3816, 'post'),
    (4602, 'post'), (4647, 'delete'), (4692, 'post'),
]
ONL_SITES = [
    (331, 'post'), (368, 'post'), (458, 'get'), (484, 'get'),
    (511, 'get'), (537, 'get'), (573, 'delete'), (599, 'delete'),
]
for ln, verb in API_SITES:
    api = insert_timeout(api, ln, verb,
                         '.timeout(const Duration(seconds: 15))',
                         'api:%d %s' % (ln, verb))
for ln, verb in ONL_SITES:
    onl = insert_timeout(onl, ln, verb,
                         '.timeout(_typedTimeout)',
                         'online:%d %s' % (ln, verb))

# ---------------- streamed client.send connect/header timeouts ----------------
api = req(api,
    '            final response = await client.send(request);',
    '            final response' + NL +
    '                = await client.send(request)' + NL +
    '                    .timeout(const Duration(seconds: 30));',
    'download send timeout')
api = req(api,
    '        streamedResponse = await client.send(request);',
    '        streamedResponse = await client' + NL +
    '            .send(request)' + NL +
    '            .timeout(const Duration(seconds: 30));',
    'upload send timeout')

# ------------------------------------------------ teardown: clearSession
api = req(api,
    "    _remoteAddress = null;" + CRLF +
    "    _connectionMode = 'offline';" + CRLF,
    "    _remoteAddress = null;" + CRLF +
    "    _connectionMode = 'offline';" + CRLF +
    CRLF +
    "    // Phase 1: no pooled socket may outlive the session it was opened" + CRLF +
    "    // under, and no preview image fetched under it should either" + CRLF +
    "    // (PERFORMANCE_REVIEW 8.4 / 8.5.5)." + CRLF +
    "    HttpPool.invalidate();" + CRLF +
    "    _clearImageCache();" + CRLF,
    'clearSession teardown')

# ------------------------------------------------ teardown: _handleUnauthorized
HU = ("  static Future<void> _handleUnauthorized() async {" + CRLF +
      "    _localToken = null;" + CRLF + CRLF +
      "    await _deleteSecure(_secureLocalToken);" + CRLF)
api = req(api, HU,
    HU + CRLF +
    "    // The laptop token is gone; forget previews cached under it (8.4)." + CRLF +
    "    _clearImageCache();" + CRLF,
    '_handleUnauthorized cache clear')

# ------------------------------------------------ helper after getter
getter_anchor = ("  static http.Client get _pooled => HttpPool.client;" + CRLF + CRLF +
                 "  static Map<String, String> _authHeaders() {")
HELPER = [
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
helper = CRLF.join(HELPER) + CRLF + CRLF
api = req(api, getter_anchor, getter_anchor.replace(getter_anchor, getter_anchor), 'noop')

# the getter block ends right before _authHeaders; insert helper between.
api = req(api, getter_anchor,
    '  static http.Client get _pooled => HttpPool.client;' + CRLF + CRLF +
    helper + '  static Map<String, String> _authHeaders() {',
    '_clearImageCache helper')

# ------------------------------------------------ teardown: pairing success
api = req(api,
    "        _baseUrl = base;" + CRLF +
    "        _connectionMode = 'local';" + CRLF,
    "        _baseUrl = base;" + CRLF +
    "        _connectionMode = 'local';" + CRLF +
    CRLF +
    "        // A fresh pin and a fresh session: sockets pooled under the old" + CRLF +
    "        // identity or the old laptop token must never be reused (8.5.5)." + CRLF +
    "        HttpPool.invalidate();" + CRLF,
    'pairing invalidate')

# ------------------------------------------------ write out
save(API, api)
save(ONL, onl)

print('OK steps: %d' % len(ok))
print('FAILURES: %s' % (fail if fail else 'none'))
