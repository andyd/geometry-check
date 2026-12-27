# Geometry Check (Fusion 360 add-in)

Repo: https://github.com/andyd/geometry-check · Detect-first: finds slightly-wrong sketch geometry,
explains it in plain language, locates it in the viewport. Fixes are opt-in and verified.

## Working rules

- **Bump `version` in `GeometryCheck/GeometryCheck.manifest` with every change to the add-in** (patch for
  fixes, minor for features), commit, then tag: `git tag -a vX.Y.Z -m "Geometry Check vX.Y.Z" && git push
  && git push origin vX.Y.Z`. Manifest version, git tag, and the palette title (read at load) always
  match. Docs-only changes outside `GeometryCheck/` don't bump.
- Add-in lives in `GeometryCheck/` (folder, .py, .manifest names must match).
- Checks: `GeometryCheck/checks/<category>/*.py`, registered in `checks/registry.py`.
- Fixtures + assertions: `tests/run_fixtures.py`, run inside Fusion (Fusion MCP `script` tool works).
- `geometry_check_mcp.py` drives the engine through the Fusion MCP without loading the add-in: scan, locate,
  fix, ignore/restore, fixtures. It is outside `GeometryCheck/`, so changes to it don't bump the version.
  `autofix()` fixes what is fairly certain (a fix exists, the geometry is not held, off-square <= 0.1 deg,
  verified) and saves the result as a new file, so the original is never saved over. `report()` numbers
  findings per sketch (`pin`), and `apply()` takes keys or those numbers.
- Offline check: `python3 tests/test_pins.py`.

## Fusion API pitfalls (learned the hard way)

- Fusion MCP scripts auto-terminate: event handlers (commands, palette) die when the script returns
  unless the script calls `adsk.autoTerminate(False)`. Real use: load via Scripts and Add-Ins.
- A Fusion MCP script that raises is rolled back (geometry it created disappears).
- Fusion loads add-ins with `__package__ = None` (module name like `__main__%2F...GeometryCheck_py`);
  don't build import names from `__package__` (crashed startup once; reverted).
- Never create and delete the palette inside one script, then call `Viewport.refresh()`: refresh pumps
  the UI event loop and a pending timer on the dead palette crashed Fusion. See highlight.clear.
- `entityToken` strings are stable across rescans of an unmodified design but CHANGE after any edit.
  `Finding.key` is therefore panel-session identity only; persistent marks (Ignore) are stored as
  Fusion **attributes on the entities** (group `GeometryCheck`), which travel with the geometry.

## Experimental fixes

- `Finding.fix` is an optional `() -> str` closure; `engine/fixer.apply_and_verify` applies it and
  re-scans. The hidden `GeometryCheckApplyFix` command runs fix/ignore/restore so each is one undo
  step; a failed verify sets `executeFailed`, which aborts the transaction.
- Fusion's solver chooses what moves. Grid fixes lock already-square touching lines first; the culprit
  fix holds one neighbor `isFixed` while constraining, then releases it. Almost-closed curves get no fix.
- `fix_cases` in the fixture suite asserts every offered fix verifies, each on a fresh copy.

## Known small gaps / open questions

- Grid broadphase can miss a pair at exactly the tolerance (float rounding); in an A-B-C-D chain of
  off-square lines, the middle lines are reported twice.
- Locate overlay: on one real sketch the red overlay did not show in the viewport
  (selection highlight did). Looks occluded by the body; a larger camera-ward lift did not fix it.
  `geometry_check_mcp.show()` solves it by assigning `CustomGraphicsShowThroughColorEffect` as the lines'
  `color` (there is no `showThrough` property on lines; setting one silently does nothing). Not yet
  ported to `engine/highlight.py`.
- **First run on a real design (2026-11-12): most offered fixes were refused by Fusion.** Of 31
  attempted, 4 applied, 2 more resolved as a side effect, 25 were refused (`VCS_SKETCH_OVER_CONSTRAINTS`
  or `VCS_SKETCH_SOLVING_FAILED`), nothing changed for those. Causes to fix in the engine, in order:
  1. Checks report on, and offer fixes for, geometry that is projected (`isReference`) or already fully
     constrained. `geometry_check_mcp._row` flags these as `held`; the engine should not offer `fix`
     there and should say the problem is inherited from the model.
  2. A9 "touching but not joined" misses indirect joins (both ends tied to a third point or a projected
     curve), so a direct Coincident is redundant and refused.
  3. No noise floor: A8 reports 0.000002 deg and A9 reports "7e-15 mm apart ... may not be closed".
     `_row` marks these `noise`; the checks should use the "touch" wording / skip them.
  4. `fix_all` re-finds targets by check + sketch + place because keys can change after an edit.
- A8 T-junctions: the corner pass only pairs lines sharing/nearly-sharing an endpoint; a line ending
  mid-way along another isn't a corner yet.
- A8 pass 3: lines neither near the square grid nor touching another line are not compared yet.
- Before M2 (body checks): per-sketch geometry snapshot (perf + pytest-able checks), Ctx scope passes,
  cross-linking via `Finding.linked_findings` keys.
