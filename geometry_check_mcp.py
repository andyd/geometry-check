"""Chat front end: drive the Geometry Check engine through the Fusion MCP `script` tool, no add-in loaded.

Used by the `geometry-check` Claude skill. Each MCP script puts this repo on sys.path, imports this module,
and calls one function; results are printed (the MCP returns stdout). Failures raise, because the MCP rolls
back a script that raises: a fix that does not verify leaves the design exactly as it was.

Finding keys are stable across rescans of an unmodified design and change after any edit, so every action
rescans and looks its finding up by key, and every modifying action prints a fresh scan.

settings: optional per-call overrides on top of ~/.geometry-check/settings.json,
e.g. {'A8': {'enabled': False}}. Pass the same overrides to the follow-up action as to the scan.
"""
import contextlib
import importlib.util
import io
import json
import math
import os
import re
import urllib.parse

import adsk.core
import adsk.fusion

from GeometryCheck.engine import fixer, highlight, scanner

REPO = os.path.dirname(os.path.abspath(__file__))


def scan(sketch=None, settings=None):
    """Print every finding as one JSON line. sketch: limit to the sketch with this name. Read-only."""
    _, _, sketches, findings = _scan(sketch, settings)
    shown = [f for f in findings if not f.ignored]
    print(f'{adsk.core.Application.get().activeDocument.name}: {len(sketches)} sketch(es) scanned, '
          f'{len(shown)} finding(s), {len(findings) - len(shown)} ignored')
    groups = {}  # identical messages print once: a design with 40 unjoined endpoints stays readable
    for f in findings:
        groups.setdefault((f.check_id, f.severity, f.message), []).append(f)
    for (check_id, severity, message), group in groups.items():
        print(f'\n[{check_id} {severity}] {message}')
        for f in group:
            print('  ' + json.dumps({'key': f.key, 'sketch': _where(f), 'fixable': f.fix is not None,
                                     'ignored': f.ignored}))


def locate(key, settings=None):
    """Select the finding's entities, zoom to it, and draw the red overlay. Follow with an MCP screenshot."""
    finding = _find(key, settings)[2]
    clear()
    highlight.locate(finding)
    print('Located:', finding.message)


def report(settings=None):
    """Print the scan as one machine-readable line, `REPORT {json}`, for the panel page. Read-only.
    Adds what the engine does not know yet: a short kind/value per finding, whether Fusion is likely
    to refuse the fix (`held`), and whether the deviation is only float rounding (`noise`)."""
    _, _, sketches, findings = _scan(settings=settings)
    order = {s.name: i for i, s in enumerate(sketches)}
    drawn, index = {}, {}  # sketch name -> its curves as 2D polylines, so the panel can draw the finding itself
    for f in findings:
        sketch = f.entities[0].parentSketch if f.entities else None
        if sketch and sketch.name not in drawn:
            drawn[sketch.name], index[sketch.name] = _sketch_geometry(sketch)
    rows = _pins(sorted((dict(_row(f), **_place(f, index)) for f in findings),
                        key=lambda r: (order.get(r['sketch'], 999), r['check'])))
    print('REPORT ' + json.dumps({
        'doc': adsk.core.Application.get().activeDocument.name, 'scanned': len(sketches), 'findings': rows,
        'sketches': drawn, 'open': _links()}, separators=(',', ':')))


def _links():
    """Links that open this design: `desk` in desktop Fusion, `web` in Fusion Team. {} if never saved."""
    doc = adsk.core.Application.get().activeDocument
    if not doc.isSaved:
        return {}
    f, q = doc.dataFile, lambda v: urllib.parse.quote(v, safe='')
    return {'desk': f'fusion360://lineageUrn={q(f.id)}&hubUrl={q(f.parentProject.parentHub.fusionWebURL)}'
                    f'&documentName={q(doc.name)}', 'web': f.fusionWebURL}


_RANK = {'Hairline gap': 0, 'Open end': 2, 'Sliver': 2}  # will fail / (default 1) fragile / needs judgment


def _pins(rows):
    """Number the open findings per sketch, worst first; findings that look and act the same share a
    number. These are the numbers on the page's map, and what `apply(pins=...)` takes from chat."""
    groups = {}  # sketch -> {group key: [rows]}, in first-seen order
    for r in rows:
        if r['ignored'] or r['rec'] == 'none':
            continue
        value = '' if r['kind'] in ('Unjoined ends', 'Open end') else r['value']
        key = (r['kind'], value, r['fixable'] and r['held'], r['rec'])
        groups.setdefault(r['sketch'], {}).setdefault(key, []).append(r)
    for by_key in groups.values():
        ranked = sorted(by_key.values(), key=lambda g: _RANK.get(g[0]['kind'], 1))  # stable
        for n, group in enumerate(ranked, 1):
            for r in group:
                r['pin'] = n
    return rows


def apply(fix=(), intended=(), pins=None, settings=None, report=False):
    """Apply the user's decisions in one undo step: mark `intended`, then `fix`. Both are finding keys
    (what the page sends). From chat use the numbers on the map instead:
    pins={'Sketch45': {'fix': [3], 'intended': [6]}}. Prints `LAST {json}` with what happened per key."""
    fix, intended = list(fix), list(intended)
    if pins:
        _, _, sketches, findings = _scan(settings=settings)
        order = {s.name: i for i, s in enumerate(sketches)}
        rows = _pins(sorted((_row(f) for f in findings), key=lambda r: (order.get(r['sketch'], 999), r['check'])))
        for sketch, choice in pins.items():
            for what, into in (('fix', fix), ('intended', intended)):
                for n in choice.get(what, ()):
                    keys = [r['key'] for r in rows if r['sketch'] == sketch and r.get('pin') == n]
                    if not keys:
                        raise RuntimeError(f'There is no finding {n} in {sketch}. Scan again.')
                    into.extend(keys)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        if intended:
            ignore_all(intended, settings)  # first: a fix can change the other findings' keys
        if fix:
            fix_all(fix, settings)
    last = {'fixed': [], 'refused': [], 'intended': intended}
    for line in buf.getvalue().splitlines():
        m = re.match(r'(FIXED|SKIPPED) (\S+)', line)
        if m:
            last['fixed' if m.group(1) == 'FIXED' else 'refused'].append(m.group(2))
        elif 'already resolved' in line:
            last['fixed'].append(line.split(' ')[0])
    print(f"Fixed {len(last['fixed'])}, Fusion refused {len(last['refused'])} (unchanged), "
          f"marked {len(intended)} as intended.")
    print('LAST ' + json.dumps(last, separators=(',', ':')))
    _summary(settings, report)


def _sketch_geometry(sketch):
    """([{p: [x0, y0, x1, y1, ...] sketch-space cm, c: construction, r: projected}], {entityToken: i})."""
    curves, index = [], {}
    for i, curve in enumerate(sketch.sketchCurves):
        evaluator = curve.geometry.evaluator
        _, t0, t1 = evaluator.getParameterExtents()
        _, stroke = evaluator.getStrokes(t0, t1, 0.002)
        curves.append({'p': [round(v, 5) for p in stroke for v in (p.x, p.y)],
                       'c': curve.isConstruction, 'r': curve.isReference})
        index[curve.entityToken] = i
    return curves, index


def _place(f, index):
    """Where the finding is, in its sketch's own 2D space: the curves to redden, the points to dot,
    and one spot to ring."""
    if not f.entities:
        return {'curves': [], 'pts': [], 'at': None}
    tokens = index.get(f.entities[0].parentSketch.name, {})
    curves, pts, ends = [], [], []
    for e in f.entities:
        if e.objectType.endswith('SketchPoint'):
            pts.append([round(e.geometry.x, 5), round(e.geometry.y, 5)])
        else:
            i = tokens.get(e.entityToken)
            if i is not None:
                curves.append(i)
            both = [getattr(e, n, None) for n in ('startSketchPoint', 'endSketchPoint')]
            ends.append([[sp.geometry.x, sp.geometry.y] for sp in both if sp])
    mean = lambda ps: [round(sum(p[k] for p in ps) / len(ps), 5) for k in (0, 1)]
    if pts:
        at = mean(pts)
    elif len(ends) >= 2 and ends[0] and ends[1]:  # two lines: ring the corner, i.e. their closest ends
        at = mean(min(((a, b) for a in ends[0] for b in ends[1]),
                      key=lambda ab: (ab[0][0] - ab[1][0]) ** 2 + (ab[0][1] - ab[1][1]) ** 2))
    else:
        flat = [p for e in ends for p in e]
        at = mean(flat) if flat else None
    return {'curves': curves, 'pts': pts, 'at': at}


_NUMBER = re.compile(r'(\d[\d.]*(?:e-?\d+)?) ?(mm|cm|in|ft|m|°)(?![a-z])')


def _row(f):
    msg = f.message
    values = [(float(n), u) for n, u in _NUMBER.findall(msg)]
    kind, value, noise, degrees = f.check_id, '', False, None
    if f.check_id == 'A9':
        gap = values[0] if values else None  # first number is the gap; the second is the tolerance
        noise = gap is None or gap[0] < 1e-6  # "touch", or apart only by float rounding
        kind = 'Unjoined ends' if noise else 'Hairline gap'
        value = 'touching' if noise else f'{gap[0]:.3g} {gap[1]}'
    elif f.check_id == 'A8':
        # ponytail: smallest angle in the message is the deviation; wrong for a rotated-grid message
        # whose rotation is smaller than the deviation. Carry the deviation on Finding to fix properly.
        dev = min((n for n, u in values if u == '°'), default=0.0)
        noise = dev < 0.001
        kind = next((k for k in ('Off vertical', 'Off horizontal') if k.lower() in msg), 'Off square')
        value = '<0.001°' if noise else f'{dev:.2g}°'
        degrees = dev
    elif f.check_id == 'A1':
        many = re.match(r'(\d+) open endpoints', msg)
        kind, value = 'Open end', f'{many.group(1)} ends' if many else ''
    elif f.check_id == 'A5':
        kind, value = 'Sliver', f'{values[0][0]:.3g} {values[0][1]}' if values else ''
    curves = [c for e in f.entities for c in _curves(e)]
    held = bool(f.fix) and bool(curves) and all(c.isReference or c.isFullyConstrained for c in curves)
    if f.ignored:
        rec = 'intended'
    elif f.fix and not held and not (noise and f.check_id == 'A8'):
        rec = 'fix'
    elif noise and f.check_id == 'A8':
        rec = 'none'  # square to within rounding: nothing to act on
    else:
        rec = 'review'
    return {'key': f.key, 'check': f.check_id, 'severity': f.severity, 'sketch': _where(f), 'kind': kind,
            'value': value, 'message': msg, 'fixable': f.fix is not None, 'held': held, 'noise': noise,
            'ignored': f.ignored, 'rec': rec, 'deg': degrees}


def _curves(entity):
    """The sketch curves a finding entity stands for: itself, or the curves ending at a point."""
    if entity.objectType.endswith('SketchPoint'):
        connected = entity.connectedEntities
        return [c for c in connected if hasattr(c, 'isReference')] if connected else []
    return [entity]


def show(key, zoom=1.0, settings=None):
    """Picture a finding: look straight at its sketch, trace the sketch so it shows through bodies (grey),
    and mark the finding (red, ringed). zoom=1 frames the whole sketch; higher zooms in on the finding.
    Follow with an MCP screenshot. Unlike locate(), nothing is selected and bodies can't hide the marks."""
    design, _, finding = _find(key, settings)
    sketch = finding.entities[0].parentSketch
    hint = finding.viewport_hint
    clear()
    ctx = scanner.Ctx(design, [sketch], {})
    world = lambda x, y: ctx.to_world(sketch, adsk.core.Point3D.create(x, y, 0))
    sub = lambda a, b: [p - q for p, q in zip(a, b)]
    origin = world(0, 0)
    ux, uy = sub(world(1, 0), origin), sub(world(0, 1), origin)
    normal = [ux[1] * uy[2] - ux[2] * uy[1], ux[2] * uy[0] - ux[0] * uy[2], ux[0] * uy[1] - ux[1] * uy[0]]

    group = design.rootComponent.customGraphicsGroups.add()

    def draw(points, rgb, weight):
        flat = [v for p in points for v in p]
        lines = group.addLines(adsk.fusion.CustomGraphicsCoordinates.create(flat), [], True, [])
        # Show-through is assigned as the entity's color (lines have no showThrough property, and Python
        # silently accepts setting one). Without it a body in front of the sketch hides the marks.
        lines.color = adsk.fusion.CustomGraphicsShowThroughColorEffect.create(
            adsk.core.Color.create(*rgb, 255), 1.0)
        lines.weight = weight

    everything, solid = [], []
    for curve in sketch.sketchCurves:
        evaluator = curve.geometry.evaluator
        _, t0, t1 = evaluator.getParameterExtents()
        _, stroke = evaluator.getStrokes(t0, t1, 0.002)
        points = [ctx.to_world(sketch, p) for p in stroke]
        everything += points
        if not curve.isConstruction:
            solid += points
        draw(points, (40, 40, 40) if not curve.isConstruction else (150, 150, 150), 2)
    everything = solid or everything  # frame the real geometry: long construction lines dwarf it
    lo = [min(p[i] for p in everything) for i in range(3)]
    hi = [max(p[i] for p in everything) for i in range(3)]
    size = max(sum((h - l) ** 2 for h, l in zip(hi, lo)) ** 0.5, 0.1)
    center = hint['center'] if hint and zoom != 1 else [(h + l) / 2 for h, l in zip(hi, lo)]
    extent = size * 1.25 / zoom

    if hint:
        for p, q in hint['segments']:
            draw([p, q], (230, 40, 40), 5)
        r = extent * 0.035  # ring sized to the view, so it is findable at any zoom
        ring = [[hint['center'][i] + r * (math.cos(a) * ux[i] + math.sin(a) * uy[i]) for i in range(3)]
                for a in [math.radians(d) for d in range(0, 361, 10)]]
        draw(ring, (230, 40, 40), 3)

    viewport = adsk.core.Application.get().activeViewport
    cam = viewport.camera
    toward = sub(cam.eye.asArray(), cam.target.asArray())
    side = 1 if sum(n * t for n, t in zip(normal, toward)) >= 0 else -1  # stay on the side the user is on
    dist = max(sum(t * t for t in toward) ** 0.5, size * 3)
    cam.target = adsk.core.Point3D.create(*center)
    cam.eye = adsk.core.Point3D.create(*[c + side * n * dist for c, n in zip(center, normal)])
    cam.upVector = adsk.core.Vector3D.create(*uy)
    cam.viewExtents = extent
    cam.isSmoothTransition = False
    viewport.camera = cam
    viewport.refresh()
    print(f'Showing {sketch.name}: {finding.message}')


def clear():
    """Erase the overlay left by locate()."""
    # ponytail: erases every custom graphics group in the root component, not only ours (the handle to
    # ours dies with the script). Tag groups by id if another add-in's overlays ever need to survive this.
    groups = _design().rootComponent.customGraphicsGroups
    for i in reversed(range(groups.count)):
        groups.item(i).deleteMe()


def fix(key, settings=None):
    """Apply the finding's fix and verify it by rescanning. Raises (so the MCP rolls back) if it fails."""
    design, cfg, finding = _find(key, settings)
    if not finding.fix:
        raise RuntimeError('There is no automatic fix for this finding.')
    if finding.ignored:
        raise RuntimeError('This finding is ignored. Restore it before fixing it.')
    ok, message = fixer.apply_and_verify(design, finding, cfg)
    if not ok:
        raise RuntimeError(message)
    print('Fixed:', message)
    scan(settings=settings)


def fix_all(keys, settings=None, report=False):
    """Fix several findings in one script, so the batch is ONE undo step. Each fix is verified. If any
    fails, this raises and the MCP rolls back the whole batch: rerun without the key it names."""
    design, cfg, _, findings = _scan(settings=settings)
    targets = []
    for key in keys:
        f = next((f for f in findings if f.key == key), None)
        if f is None:
            raise RuntimeError(f'Finding {key} is out of date. Scan again.')
        if not f.fix or not f.viewport_hint:
            raise RuntimeError(f'Finding {key} has no automatic fix.')
        targets.append((key, f.check_id, _where(f), f.viewport_hint['center']))
    apart = lambda f, c: sum((a - b) ** 2 for a, b in zip(f.viewport_hint['center'], c)) ** 0.5
    for key, check_id, sketch, center in targets:
        # Keys can change once the sketch is edited, so re-find each target by check + sketch + place.
        # ponytail: 0.5 mm match radius; two same-check findings closer than that could be swapped.
        findings = _scan(settings=settings)[3]
        near = [f for f in findings if f.check_id == check_id and _where(f) == sketch and f.fix
                and not f.ignored and f.viewport_hint and apart(f, center) < 0.05]
        if not near:
            print(f'{key} ({sketch}): already resolved by an earlier fix in this batch')
            continue
        finding = min(near, key=lambda f: apart(f, center))
        constraints = finding.entities[0].parentSketch.geometricConstraints
        before = constraints.count
        ok, message = fixer.apply_and_verify(design, finding, cfg)
        if ok:
            print(f'FIXED {key} ({sketch}): {message}')
        elif constraints.count == before:
            # Fusion refused the constraint and added nothing, so there is nothing to undo: carry on.
            print(f'SKIPPED {key} ({sketch}): {message}')
        else:
            raise RuntimeError(f'{key} ({sketch}): {message} The whole batch was rolled back; '
                               f'rerun it without {key}.')
    _summary(settings, report)


def ignore_all(keys, settings=None, report=False):
    """Mark several findings as intended in one undo step."""
    findings = _scan(settings=settings)[3]
    chosen = [next((f for f in findings if f.key == key), None) for key in keys]
    if None in chosen:
        raise RuntimeError(f'Finding {keys[chosen.index(None)]} is out of date. Scan again.')
    for f in chosen:
        scanner.mark_intended(f)
    print(f'Marked {len(chosen)} finding(s) as intended.')
    _summary(settings, report)


def autofix(suffix=' (checked)', max_angle=0.1, save=True, settings=None, report=False):
    """Review-and-fix in one go, non-destructively: fix what we are fairly sure about, print a short
    text report, and save the result as a NEW file next to the original (the original is not saved).

    Fairly sure = an automatic fix exists, the geometry is not held by projection or other constraints,
    and for off-square findings the deviation is at most max_angle degrees (a bigger angle may be a
    deliberate one). Every fix is verified by rescanning; one Fusion refuses is skipped and reported."""
    app = adsk.core.Application.get()
    doc = app.activeDocument
    if save and not doc.isSaved:
        raise RuntimeError('Save this design once first, so there is a folder to put the checked copy in.')
    before = [_row(f) for f in _scan(settings=settings)[3]]
    sure = [r for r in before if r['rec'] == 'fix' and (r['deg'] is None or r['deg'] <= max_angle)]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fix_all([r['key'] for r in sure], settings)
    kinds = {r['key']: f"{r['kind']} in {r['sketch']}" + (f" ({r['value']})" if r['value'] else '') for r in sure}
    fixed, refused = [], []
    for line in buf.getvalue().splitlines():
        m = re.match(r'(FIXED|SKIPPED) (\S+)', line)
        if m:
            (fixed if m.group(1) == 'FIXED' else refused).append(kinds[m.group(2)])
        elif 'already resolved' in line:
            fixed.append(kinds[line.split(' ')[0]] + ', cleared by an earlier fix')
    after = [_row(f) for f in _scan(settings=settings)[3]]
    left = [r for r in after if not r['ignored'] and r['rec'] != 'none']
    print(f'{doc.name}: fixed {len(fixed)}, Fusion refused {len(refused)}, {len(left)} left for you.')
    for title, items in (('Fixed', fixed), ('Refused by Fusion, unchanged', refused)):
        if items:
            print(f'\n{title}:')
            for item in items:
                print('  ' + item)
    if left:
        print('\nLeft for you (no safe automatic fix):')
        tally = {}
        for r in left:
            why = ('held by constraints or projected' if r['held'] else 'angle may be deliberate' if r['deg']
                   else 'needs your judgment')
            tally[(r['sketch'], r['kind'], why)] = tally.get((r['sketch'], r['kind'], why), 0) + 1
        for (sketch, kind, why), n in tally.items():
            print(f'  {sketch}: {n} x {kind} ({why})')
    if report:
        print('AUTO ' + json.dumps({'source': doc.name, 'fixed': fixed, 'refused': refused}))
    if not fixed:
        print('\nNothing was changed, so no copy was saved.')
        return
    if not save:
        print('\nFixes applied in the open design; not saved (save=False).')
        return
    name = doc.name + suffix
    if not doc.saveAs(name, doc.dataFile.parentFolder, 'Geometry Check: automatic fixes applied', ''):
        raise RuntimeError('The fixes were applied but the copy could not be saved. Use File > Save As.')
    print(f'\nSaved as "{name}" in the same folder. The original file was not saved over.')


def ignore(key, settings=None):
    """Mark the finding as intended (attributes on its entities, saved with the design)."""
    scanner.mark_intended(_find(key, settings)[2])
    scan(settings=settings)


def restore(key, settings=None):
    """Remove the intended mark, so the finding shows in scans again."""
    scanner.unmark_intended(_find(key, settings)[2])
    scan(settings=settings)


def fixtures():
    """Run tests/run_fixtures.py: builds every fixture in a scratch design, raises on any failure."""
    spec = importlib.util.spec_from_file_location('gc_fixtures', os.path.join(REPO, 'tests', 'run_fixtures.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.run('')


def use(doc_name):
    """Make the open document with this name the active one. Finding keys only mean something in the
    design they were scanned from, so panel actions call this first; without it a click after the user
    switches tabs fails as 'out of date' or, worse, acts on another design."""
    app = adsk.core.Application.get()
    if app.activeDocument and app.activeDocument.name == doc_name:
        return
    for doc in app.documents:
        if doc.name == doc_name:
            doc.activate()
            return
    raise RuntimeError(f'{doc_name} is not open in Fusion. Open it, then try again.')


def _summary(settings, report_too=False):
    """One line after a batch; a full scan() listing would drown the batch's own results.
    report_too: also print the REPORT line (the panel asks for it; it is ~50 KB, so chat use does not)."""
    findings = _scan(settings=settings)[3]
    ignored = sum(f.ignored for f in findings)
    print(f'Now: {len(findings) - ignored} finding(s), {ignored} ignored')
    if report_too:
        report(settings)


def _design():
    design = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
    if not design:
        raise RuntimeError('No active design. Open a design in the Design workspace, then scan.')
    return design


def _scan(sketch=None, settings=None):
    design = _design()
    cfg = scanner.load_settings()
    for k, v in (settings or {}).items():
        cfg[k] = {**cfg.get(k, {}), **v} if isinstance(v, dict) else v
    sketches = scanner.all_sketches(design)
    if sketch:
        sketches = [s for s in sketches if s.name == sketch]
        if not sketches:
            raise RuntimeError(f'No sketch named {sketch!r} in this design.')
    return design, cfg, sketches, scanner.scan(design, cfg, sketches)


def _find(key, settings):
    design, cfg, _, findings = _scan(settings=settings)
    finding = next((f for f in findings if f.key == key), None)
    if finding is None:
        raise RuntimeError(f'Finding {key} is out of date (the design changed, or it is fixed). Scan again.')
    return design, cfg, finding


def _where(finding):
    try:
        return finding.entities[0].parentSketch.name
    except (IndexError, AttributeError, RuntimeError):
        return ''
