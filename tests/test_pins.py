"""Offline check (no Fusion): map pin numbering and apply(pins=...) resolve to the right finding keys.
Run: python3 tests/test_pins.py"""
import os
import sys
import types

for name in ('adsk', 'adsk.core', 'adsk.fusion', 'GeometryCheck', 'GeometryCheck.engine'):
    sys.modules.setdefault(name, types.ModuleType(name))
for name in ('fixer', 'highlight', 'scanner'):
    setattr(sys.modules['GeometryCheck.engine'], name, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import geometry_check_mcp as gc


def row(key, sketch, kind, value='', rec='review', held=False, ignored=False):
    return {'key': key, 'sketch': sketch, 'kind': kind, 'value': value, 'rec': rec, 'held': held,
            'fixable': rec == 'fix' or held, 'ignored': ignored, 'check': key.split(':')[0]}


rows = gc._pins([
    row('A1:a', 'S1', 'Open end'), row('A1:b', 'S1', 'Open end'),            # same look: share a number
    row('A8:c', 'S1', 'Off square', '0.04°', rec='fix'),
    row('A8:n', 'S1', 'Off square', '<0.001°', rec='none'),                  # rounding only: no number
    row('A9:d', 'S1', 'Hairline gap', '0.04 mm', held=True),
    row('A9:e', 'S1', 'Unjoined ends', 'touching', rec='fix'),
    row('A1:i', 'S1', 'Open end', ignored=True),                             # marked intended: no number
    row('A9:f', 'S2', 'Unjoined ends', 'touching', rec='fix'),               # numbering restarts per sketch
])
pins = {r['key']: r.get('pin') for r in rows}
assert pins == {'A9:d': 1, 'A8:c': 2, 'A9:e': 3, 'A1:a': 4, 'A1:b': 4, 'A8:n': None, 'A1:i': None, 'A9:f': 1}, pins

# apply(pins=...) must turn "fix 3, intended 4 in S1" into those findings' keys
calls = {}
gc._scan = lambda settings=None: (None, None, [types.SimpleNamespace(name='S1'), types.SimpleNamespace(name='S2')], rows)
gc._row = lambda r: r
gc.fix_all = lambda keys, settings=None: calls.__setitem__('fix', keys)
gc.ignore_all = lambda keys, settings=None: calls.__setitem__('intended', keys)
gc._summary = lambda *a: None
gc.apply(pins={'S1': {'fix': [3], 'intended': [4]}})
assert calls == {'fix': ['A9:e'], 'intended': ['A1:a', 'A1:b']}, calls
try:
    gc.apply(pins={'S1': {'fix': [9]}})
    raise SystemExit('expected an error for a number that is not on the map')
except RuntimeError as e:
    assert 'no finding 9' in str(e)
print('pins ok')
