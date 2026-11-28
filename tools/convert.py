"""convert.py: Cobblemon (Bedrock .geo.json + .animation.json + poser) -> skinned .glb for Pixelmon's Assimp renderer.

Usage:  uv run --with numpy python -I tools/convert.py <dex_folder e.g. 0001_bulbasaur> [--cobblemon ./cobblemon]
                                                     [--out ./out/<dex_folder>]
Converts the folder's base model (first variation of its first resolver) and writes <model>.glb + <model>.report.json.

Conventions (all taken from Blockbench's own Bedrock importer and cube code, so the result matches what Blockbench and
Cobblemon show):
  * Bedrock -> Blockbench space: pivots/origins/positions negate X; rotations negate X and Y; Euler order ZYX.
  * A bone's local transform is T(pivot - parent pivot + anim position) * R(rest rot + anim rot) * S(anim scale);
    cube vertices are absolute model coordinates relative to their bone's pivot, cubes rotate about their own pivot.
  * Box UV layout and per-face vertex order are copied from Blockbench (Cube.updateUV / BufferGeometry.setShape).
  * Blockbench space faces -Z; the GLB is turned a half turn about Y (front at +Z, Y up), units stay in pixels.

Pixelmon specifics (see client/render/entity/renderers/assimp):
  * meshes without bones are never drawn, so this writes ONE skinned mesh, each vertex weighted 1.0 to its bone;
  * head-look rotates in the head bone's parent frame, so the look bone gets a static `<name>_base` parent on its pivot;
  * animations are looked up by clip name (idle, walk, fly, swim, idle_swim), sampled at 20 fps (one key per tick)
    with keys at 0 and at the clip length so the renderer's modulo loop never extrapolates.
"""
import argparse, glob, json, math, os, re, struct, sys
from fractions import Fraction
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # for kposer: `python -I` leaves the script dir out

# where things are inside a Cobblemon clone (see fetch_cobblemon.py)
ASSETS_SUBDIR = 'common/src/main/resources/assets/cobblemon'
SPECIES_SUBDIR = 'common/src/main/resources/data/cobblemon/species'

FPS = 20
MAX_JOINTS = 200  # Pixelmon's shaders: uniform mat4 bones[...], 200 set per draw


# ---------------------------------------------------------------- maths
def _rx(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def _ry(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rz(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def euler(deg):
    """Blockbench/three.js Euler order 'ZYX' (degrees) -> 3x3."""
    x, y, z = (math.radians(v) for v in deg)
    return _rz(z) @ _ry(y) @ _rx(x)


def quat(m):
    t = m[0, 0] + m[1, 1] + m[2, 2]
    if t > 0:
        s = math.sqrt(t + 1) * 2
        q = ((m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s, 0.25 * s)
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        q = (0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s, (m[2, 1] - m[1, 2]) / s)
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        q = ((m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s, (m[0, 2] - m[2, 0]) / s)
    else:
        s = math.sqrt(1 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        q = ((m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s, (m[1, 0] - m[0, 1]) / s)
    n = math.sqrt(sum(v * v for v in q))
    return tuple(v / n for v in q)


def trs(t, r3, s=(1, 1, 1)):
    m = np.eye(4)
    m[:3, :3] = r3 @ np.diag(s)
    m[:3, 3] = t
    return m


F3 = np.diag([-1.0, 1.0, -1.0])  # half turn about Y: Blockbench front (-Z) -> glTF front (+Z)
F4 = np.eye(4)
F4[:3, :3] = F3


# ---------------------------------------------------------------- molang (the subset Cobblemon's animations use)
def _clamp(v, a, b):
    return max(min(a, b), min(max(a, b), v))


MATH = {
    'm_sin': lambda d: math.sin(math.radians(d)), 'm_cos': lambda d: math.cos(math.radians(d)),
    'm_asin': lambda v: math.degrees(math.asin(v)), 'm_acos': lambda v: math.degrees(math.acos(v)),
    'm_atan': lambda v: math.degrees(math.atan(v)), 'm_atan2': lambda y, x: math.degrees(math.atan2(y, x)),
    'm_clamp': _clamp, 'm_abs': abs, 'm_mod': math.fmod, 'm_round': round, 'm_pow': math.pow, 'm_min': min,
    'm_max': max, 'm_sqrt': math.sqrt, 'm_ceil': math.ceil, 'm_floor': math.floor, 'm_trunc': math.trunc,
    'm_exp': math.exp, 'm_ln': math.log, 'm_lerp': lambda a, b, t: a + (b - a) * t, 'm_pi': math.pi,
    # random has no meaning in a baked clip: use the middle of the range, deterministically
    'm_random': lambda a=0, b=1: (a + b) / 2, 'm_random_integer': lambda a, b: round((a + b) / 2),
    'm_die_roll': lambda n, a, b: n * (a + b) / 2, 'm_hermite_blend': lambda t: 3 * t * t - 2 * t * t * t,
}
_cache = {}
molang_failures = {}


class _Names(dict):
    """Molang reads an unknown name (NaN, speed, ...) as 0."""
    def __missing__(self, k):
        return 0.0


def molang(expr):
    """Compile a Molang expression to f(t). Queries other than anim_time (riding inputs, velocities) are 0."""
    if isinstance(expr, (int, float)):
        v = float(expr)
        return lambda t: v
    if expr in _cache:
        return _cache[expr]
    src = expr.lower().replace('\n', ' ').strip().rstrip(';')
    src = re.sub(r'\breturn\b', '', src)
    src = re.sub(r'\bquery\.', 'q.', src)
    src = re.sub(r'\bvariable\.', 'v.', src)
    src = re.sub(r'\bq\.anim_time\b|\bq\.life_time\b', ' t ', src)
    src = re.sub(r'\bmath\.pi\b', ' m_pi ', src)
    src = re.sub(r'\bmath\.([a-z_]+)', r'm_\1', src)
    src = re.sub(r'\b(?:q|v|c|t|temp|context|pokemon)\.[a-z_0-9.]+(?:\([^()]*\))?', ' 0 ', src)
    src = src.replace('&&', ' and ').replace('||', ' or ')
    src = re.sub(r'!(?!=)', ' not ', src)
    # a ? b : c  ->  (b if a else c), single level (all Cobblemon uses)
    src = src.strip()  # a leading ' t ' would be an IndentationError
    m = re.fullmatch(r'(.+?)\?(.+?):(.+)', src)
    if m:
        src = f'(({m.group(2)}) if ({m.group(1)}) else ({m.group(3)}))'
    try:
        code = compile(src, '<molang>', 'eval')
        f0 = lambda t, code=code: float(eval(code, {'__builtins__': {}}, _Names(MATH, t=t)))
        f0(0.0)
        f = f0
    except Exception as e:  # keep converting; report what was lost
        molang_failures[expr] = f'{type(e).__name__}: {e}'
        f = lambda t: 0.0
    _cache[expr] = f
    return f


def anim_time_period(exprs):
    """Loop length for a clip with no keyframes: least common multiple of the periods of its sin/cos terms
    (Cobblemon writes them as q.anim_time*90*4 etc., i.e. degrees per second)."""
    periods = []
    for e in exprs:
        for m in re.finditer(r'(?:q|query)\.anim_time\s*((?:\*\s*[\d.]+\s*)+)|((?:[\d.]+\s*\*\s*)+)(?:q|query)\.anim_time',
                             e.lower()):
            nums = re.findall(r'[\d.]+', m.group(1) or m.group(2))
            k = math.prod(float(n) for n in nums)
            if k > 0:
                periods.append(Fraction(360 / k).limit_denominator(40))
    if not periods:
        return 2.0
    num, den = 1, 0
    for p in periods:
        num = math.lcm(num, p.numerator)
        den = math.gcd(den, p.denominator) if den else p.denominator
    period = float(Fraction(num, den))
    return period if period <= 12 else max(float(p) for p in periods)


# ---------------------------------------------------------------- bedrock animation channels
def _vec(v):
    if isinstance(v, list):
        return [molang(x) for x in v]
    f = molang(v)
    return [f, f, f]


class Channel:
    """One bone channel (rotation/position/scale) evaluated the way Blockbench plays it."""

    def __init__(self, data, loop):
        self.const = None
        self.kfs = []  # (time, pre[3], post[3], mode)
        self.loop = loop
        self.exprs = []
        if not isinstance(data, dict) or not data or not all(re.fullmatch(r'[\d.]+', k) for k in data):
            self.const = _vec(data)
            self.exprs = data if isinstance(data, list) else [data]
            return
        for k, v in data.items():
            mode = 'linear'
            if isinstance(v, dict):
                mode = v.get('lerp_mode', 'linear')
                post = v.get('post', v.get('pre'))
                pre = v.get('pre', post)
            else:
                pre = post = v
            self.kfs.append((float(k), _vec(pre), _vec(post), mode))
            for x in (pre, post):
                self.exprs += x if isinstance(x, list) else [x]
        self.kfs.sort(key=lambda k: k[0])

    def length(self):
        return self.kfs[-1][0] if self.kfs else 0.0

    def at(self, t):
        if self.const is not None:
            return np.array([f(t) for f in self.const])
        kfs, eps = self.kfs, 1 / 1200
        before = max((k for k in kfs if k[0] < t), key=lambda k: k[0], default=None)
        after = min((k for k in kfs if k[0] >= t), key=lambda k: k[0], default=None)
        ev = lambda vec: np.array([f(t) for f in vec])
        if before and abs(before[0] - t) < eps:
            return ev(before[2])
        if after and abs(after[0] - t) < eps:
            return ev(after[1] if before else after[2])
        if before and not after:
            return ev(before[2])
        if after and not before:
            return ev(after[1])
        if before[3] == 'step':
            return ev(before[2])
        a = (t - before[0]) / (after[0] - before[0])
        if before[3] != 'catmullrom' and after[3] != 'catmullrom':
            b0, a0 = ev(before[2]), ev(after[1])
            return b0 + (a0 - b0) * a
        i = kfs.index(before)
        bp = kfs[i - 1] if i > 0 else None
        ap = kfs[i + 2] if i + 2 < len(kfs) else None
        if self.loop and len(kfs) >= 3:
            bp = bp or kfs[-2]
            ap = ap or kfs[1]
        pts = []
        if bp:
            pts.append(ev(bp[2]))
        pts += [ev(before[2]), ev(after[1])]
        if ap:
            pts.append(ev(ap[1]))
        u = (a + (1 if bp else 0)) / (len(pts) - 1)
        return _spline(pts, u)


def _spline(pts, u):
    """three.js SplineCurve.getPoint (uniform Catmull-Rom, end points repeated), y component only."""
    p = (len(pts) - 1) * u
    ip = int(math.floor(p))
    w = p - ip
    if ip >= len(pts) - 1:
        ip, w = len(pts) - 2, 1.0
    p0 = pts[ip - 1 if ip > 0 else ip]
    p1, p2 = pts[ip], pts[min(ip + 1, len(pts) - 1)]
    p3 = pts[min(ip + 2, len(pts) - 1)]
    v0, v1 = (p2 - p0) * 0.5, (p3 - p1) * 0.5
    t2, t3 = w * w, w * w * w
    return (2 * p1 - 2 * p2 + v0 + v1) * t3 + (-3 * p1 + 3 * p2 - 2 * v0 - v1) * t2 + v0 * w + p1


# ---------------------------------------------------------------- geometry
# Blockbench face corner order (BufferGeometry.setShape) as (x, y, z) picks from (from, to): 0 = from, 1 = to.
FACES = {
    'east': [(1, 1, 1), (1, 1, 0), (1, 0, 1), (1, 0, 0)],
    'west': [(0, 1, 0), (0, 1, 1), (0, 0, 0), (0, 0, 1)],
    'up': [(0, 1, 0), (1, 1, 0), (0, 1, 1), (1, 1, 1)],
    'down': [(0, 0, 1), (1, 0, 1), (0, 0, 0), (1, 0, 0)],
    'south': [(0, 1, 1), (1, 1, 1), (0, 0, 1), (1, 0, 1)],
    'north': [(1, 1, 0), (0, 1, 0), (1, 0, 0), (0, 0, 0)],
}
NORMALS = {'east': (1, 0, 0), 'west': (-1, 0, 0), 'up': (0, 1, 0), 'down': (0, -1, 0), 'south': (0, 0, 1),
           'north': (0, 0, -1)}


def box_uv(size, offset, mirror):
    """Blockbench Cube.updateUV for box UV: face -> [u1, v1, u2, v2] in texture pixels."""
    sx, sy, sz = size
    fl = [['east', [0, sz], [sz, sy]], ['west', [sz + sx, sz], [sz, sy]], ['up', [sz + sx, sz], [-sx, -sz]],
          ['down', [sz + sx * 2, 0], [-sx, sz]], ['south', [sz * 2 + sx, sz], [sx, sy]], ['north', [sz, sz], [sx, sy]]]
    if mirror:
        for f in fl:
            f[1][0] += f[2][0]
            f[2][0] *= -1
        fl[0][1:], fl[1][1:] = fl[1][1:], fl[0][1:]
    return {f: [fr[0] + offset[0], fr[1] + offset[1], fr[0] + sz_[0] + offset[0], fr[1] + sz_[1] + offset[1]]
            for f, fr, sz_ in fl}


class Bone:
    def __init__(self, b):
        self.name = b['name']
        self.parent_name = b.get('parent')
        p = b.get('pivot', [0, 0, 0])
        self.pivot = np.array([-p[0], p[1], p[2]], float)
        r = b.get('rotation', [0, 0, 0])
        self.rot = np.array([-r[0], -r[1], r[2]], float)
        self.mirror = b.get('mirror', False)
        self.inflate = b.get('inflate')
        self.cubes = b.get('cubes', [])
        self.parent, self.children = None, []


def load_geo(path):
    g = json.load(open(path, encoding='utf-8'))['minecraft:geometry'][0]
    bones = [Bone(b) for b in g['bones']]
    by = {b.name.lower(): b for b in bones}
    for b in bones:
        if b.parent_name:
            b.parent = by[b.parent_name.lower()]
            b.parent.children.append(b)
    d = g['description']
    return d, bones


def quads(bone):
    """Yield (face, 4 corner positions in Blockbench model space, 4 uv pixel coords, normal) for a bone's cubes."""
    for c in bone.cubes:
        o, s = c['origin'], c['size']
        inf = c.get('inflate', bone.inflate) or 0.0
        frm = np.array([-(o[0] + s[0]), o[1], o[2]], float) - inf
        to = np.array([-(o[0] + s[0]) + s[0], o[1] + s[1], o[2] + s[2]], float) + inf
        mirror = c.get('mirror', bone.mirror)
        uv = box_uv(s, c.get('uv', [0, 0]), mirror)
        R = np.eye(3)
        cp = np.zeros(3)
        if 'rotation' in c:
            r = c['rotation']
            R = euler((-r[0], -r[1], r[2]))
            p = c.get('pivot', [0, 0, 0])
            cp = np.array([-p[0], p[1], p[2]], float)
        for face, corners in FACES.items():
            u1, v1, u2, v2 = uv[face]
            if u1 == u2 or v1 == v2:  # zero-area face in the texture (flat cube side): Blockbench skips it too
                continue
            pts = [R @ (np.array([to[i] if k else frm[i] for i, k in enumerate(cn)]) - cp) + cp for cn in corners]
            uvs = [(u1, v1), (u2, v1), (u1, v2), (u2, v2)]
            yield face, pts, uvs, R @ np.array(NORMALS[face], float)


# ---------------------------------------------------------------- poser -> Pixelmon clip names
# Pixelmon clip -> Cobblemon pose types it may come from (first preferred), and whether it is a water clip
CLIP_POSES = {'sleep': (['SLEEP'], False), 'idle': (['STAND', 'NONE'], False), 'walk': (['WALK'], False), 'fly': (['FLY', 'HOVER'], None),
              'swim': (['SWIM'], True), 'idle_swim': (['FLOAT'], True)}
# conditions that make a pose a special case (jumping, sprinting, gliding, riding...) when they are NOT negated
_SPECIAL = re.compile(r'(?<![!\w.])q\.(in_air|is_sprinting|is_gliding|is_riding|has_passenger|is_moving_backwards|'
                      r'is_holding_item|is_sleeping)\b')


# Cobblemon's named animations (battle moves, faint, cry) -> clip names in the glb. Pixelmon never plays these by
# itself, but battle animation configs can (pixelmon:pokemon_animation). Cobblemon's 'special' is a special-move
# animation, so it is renamed: Pixelmon's own 'special' clip means something else.
NAMED_CLIPS = {'faint': 'faint', 'cry': 'cry', 'physical': 'physical', 'special': 'special_attack',
               'status': 'status', 'recoil': 'recoil'}
_NAMED = re.compile(r"""(?:\bq\.bedrock\w*|\bbedrock\w*)\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]""")


def named_clips(poser_text):
    """{clip: (group, name)} for Cobblemon's named animations referenced anywhere in a poser (JSON or Kotlin)."""
    out = {}
    for g, n in _NAMED.findall(poser_text):
        if n in NAMED_CLIPS and NAMED_CLIPS[n] not in out:
            out[NAMED_CLIPS[n]] = (g, n)
    return out


def clips_from_poser(poser):
    """Pixelmon clip -> (animation group, animation name), and the first look bone, from the poser's poses.
    Battle poses are skipped; a pose whose condition is a special case (q.in_air, q.is_sprinting, ...) only wins when
    nothing plainer offers that pose type; land clips skip water poses and water clips prefer them.
    Also returns {clip: parts the chosen pose hides} (transformedParts with isVisible false: Pidgey's open wings on
    the ground, Decidueye's arrow...)."""
    best, look = {}, None
    for order, (pname, pose) in enumerate(poser.get('poses', {}).items()):
        anims = [a for a in pose.get('animations', []) if isinstance(a, str)]
        if look is None:
            for a in anims:
                m = re.match(r"\s*q\.look\('([^']+)'", a)
                if m:
                    look = m.group(1)
                    break
        battle = bool(pose.get('isBattle'))  # battle poses only when nothing else offers the pose type
        prim = [re.match(r"\s*q\.bedrock\('([^']+)',\s*'([^']+)'", a) for a in anims]
        prim = [m.groups() for m in prim if m]
        if not prim:
            continue
        types = pose.get('poseTypes', [])
        hidden = frozenset(str(tp.get('part', '')).lower() for tp in pose.get('transformedParts', []) or []
                           if isinstance(tp, dict) and tp.get('isVisible') is False)
        water = bool(pose.get('isTouchingWater') or pose.get('isUnderWater'))
        special = bool(pose.get('_special') or _SPECIAL.search(str(pose.get('condition', '')).lower()))
        if battle and ('STAND' in types or not types):  # the battle stance: Pixelmon plays it via a battle model
            score = (special, water, 'STAND' not in types, order)
            if 'battle_idle' not in best or score < best['battle_idle'][0]:
                best['battle_idle'] = (score, prim[0], hidden)
        for clip, (want, wants_water) in CLIP_POSES.items():
            for rank, pt in enumerate(want):
                if pt not in types:
                    continue
                if wants_water is False and water:
                    continue
                score = (battle, special, rank, 0 if wants_water is None or water == wants_water else 1, order)
                if clip not in best or score < best[clip][0]:
                    best[clip] = (score, prim[0], hidden)
                break
    return {c: v[1] for c, v in best.items()}, look, {c: v[2] for c, v in best.items()}


# ---------------------------------------------------------------- glb writer
def build(geo_path, anim_paths, poser_path, out_path, clip_override=None):
    """Convert one model. clip_override ({clip: (group, name)}) replaces the clips picked from the poser: used for
    the battle model, whose 'idle' is the battle stance."""
    desc, bones = load_geo(geo_path)
    W, H = desc['texture_width'], desc['texture_height']
    if poser_path.endswith('.kt'):
        import kposer
        poser = kposer.parse(poser_path)
    else:
        poser = json.load(open(poser_path, encoding='utf-8'))
    clip_src, look, clip_hidden = clips_from_poser(poser)
    for c, src in named_clips(open(poser_path, encoding='utf-8').read()).items():
        clip_src.setdefault(c, src)
    all_clips = dict(clip_src)
    if clip_override is not None:  # an overridden clip hides what the pose its animation came from hides
        by_src = {}
        for c in sorted(clip_hidden, key=lambda c: c != 'battle_idle'):
            by_src.setdefault(all_clips[c], clip_hidden[c])
        clip_hidden = {c: by_src.get(src, frozenset()) for c, src in clip_override.items()}
        clip_src = dict(clip_override)
    for c in clip_src:  # cry, faint...: played over the standing pose, so they hide what it hides
        clip_hidden.setdefault(c, clip_hidden.get('idle', frozenset()))
    anims = {}
    for p in anim_paths:
        anims.update(json.load(open(p, encoding='utf-8')).get('animations', {}))

    bin_ = bytearray()
    views, accs = [], []

    def view(data, target=None):
        while len(bin_) % 4:
            bin_.append(0)
        v = {'buffer': 0, 'byteOffset': len(bin_), 'byteLength': len(data)}
        if target:
            v['target'] = target
        bin_.extend(data)
        views.append(v)
        return len(views) - 1

    def acc(arr, ctype, typ, target=None, mm=False):
        a = {'bufferView': view(arr.tobytes(), target), 'componentType': ctype, 'count': len(arr), 'type': typ}
        if mm:
            flat = arr.reshape(len(arr), -1)
            a['min'], a['max'] = flat.min(0).tolist(), flat.max(0).tolist()
        accs.append(a)
        return len(accs) - 1

    # nodes: Blockbench-space local transforms, conjugated by F into glTF space
    root_name = desc['identifier'].replace('geometry.', '')
    nodes = [{'name': root_name, 'children': []}]
    node_of, rest_t, G = {}, {}, {}
    look_l = look.lower() if look else None

    def add(b, parent_idx, parent_G):
        pp = b.parent.pivot if b.parent else np.zeros(3)
        t = b.pivot - pp
        if b.name.lower() == look_l:
            nodes.append({'name': b.name + '_base', 'translation': (F3 @ t).tolist(), 'children': []})
            nodes[parent_idx]['children'].append(len(nodes) - 1)
            parent_idx, parent_G, t = len(nodes) - 1, parent_G @ trs(t, np.eye(3)), np.zeros(3)
        R = euler(b.rot)
        nodes.append({'name': b.name, 'translation': (F3 @ t).tolist(), 'rotation': list(quat(F3 @ R @ F3)),
                      'children': []})
        i = len(nodes) - 1
        nodes[parent_idx]['children'].append(i)
        node_of[b.name], rest_t[b.name] = i, t
        G[b.name] = parent_G @ trs(t, R)
        for c in b.children:
            add(c, i, G[b.name])

    for b in bones:
        if b.parent is None:
            add(b, 0, np.eye(4))

    by_name = {b.name.lower(): b for b in bones}
    owner = {b.name: b for b in bones if b.cubes}  # the joint each bone's cubes are skinned to
    if len(owner) > MAX_JOINTS:
        # Static-bone merging: a bone that no clip animates (and that isn't the look bone) never moves relative to
        # its parent, so its cubes can ride on the nearest ancestor that does move (or the root bone). Same result
        # on screen, fewer joints.
        live = {by_name[look_l].name} if look_l in by_name else set()
        for group, aname in clip_src.values():
            a = anims.get(f'animation.{group}.{aname}') or {}
            live |= {by_name[bn.lower()].name for bn in a.get('bones', {}) if bn.lower() in by_name}
        live |= {by_name[bn].name for h in clip_hidden.values() for bn in h if bn in by_name}
        for name in owner:
            b = by_name[name.lower()]
            while b.name not in live and b.parent is not None:
                b = b.parent
            owner[name] = b
    joints = list({id(o): o for o in owner.values()}.values())
    if len(joints) > MAX_JOINTS:
        raise SystemExit(f'{len(joints)} animated bones > {MAX_JOINTS}, even after merging static bones')
    jidx = {b.name: i for i, b in enumerate(joints)}
    jidx.update({name: jidx[o.name] for name, o in owner.items()})
    pos, nor, uv, jn, wt, ind = [], [], [], [], [], []
    for b in (b for b in bones if b.cubes):
        Gb = G[b.name]
        for face, pts, uvs, n in quads(b):
            base = len(pos)
            for p_, (u, v) in zip(pts, uvs):
                world = Gb[:3, :3] @ (p_ - b.pivot) + Gb[:3, 3]  # rest pose, Blockbench space
                pos.append(F3 @ world)
                nor.append(F3 @ Gb[:3, :3] @ n)
                uv.append((u / W, v / H))
                jn.append((jidx[b.name], 0, 0, 0))
                wt.append((1.0, 0.0, 0.0, 0.0))
            ind += [base, base + 2, base + 1, base + 2, base + 3, base + 1]
    ibm = [np.linalg.inv(F4 @ G[b.name] @ F4).T.flatten() for b in joints]
    big = len(pos) > 65535
    prim = {'attributes': {
        'POSITION': acc(np.array(pos, np.float32), 5126, 'VEC3', 34962, True),
        'NORMAL': acc(np.array(nor, np.float32), 5126, 'VEC3', 34962),
        'TEXCOORD_0': acc(np.array(uv, np.float32), 5126, 'VEC2', 34962),
        'JOINTS_0': acc(np.array(jn, np.uint16 if len(joints) > 255 else np.uint8), 5123 if len(joints) > 255 else 5121,
                        'VEC4', 34962),
        'WEIGHTS_0': acc(np.array(wt, np.float32), 5126, 'VEC4', 34962)},
        'indices': acc(np.array(ind, np.uint32 if big else np.uint16), 5125 if big else 5123, 'SCALAR', 34963),
        'material': 0}
    nodes.append({'name': root_name + '_mesh', 'mesh': 0, 'skin': 0})
    nodes[0]['children'].append(len(nodes) - 1)

    # animations
    report = {'clips': {}, 'clip_src': all_clips, 'look_bone': look, 'joints': len(joints), 'bones': len(bones), 'vertices': len(pos)}
    gl_anims = []
    for clip, (group, aname) in clip_src.items():
        key = f'animation.{group}.{aname}'
        a = anims.get(key)
        if a is None:
            report['clips'][clip] = f'missing {key}'
            continue
        loop = a.get('loop') is True
        chans = {}
        for bn, chs in a.get('bones', {}).items():
            b = by_name.get(bn.lower())
            if b is None:
                continue
            chans[b.name] = {c: Channel(chs[c], loop) for c in ('rotation', 'position', 'scale') if c in chs}
        hidden = {by_name[bn].name for bn in clip_hidden.get(clip, ()) if bn in by_name}
        for bn in hidden:
            chans.setdefault(bn, {})
        length = a.get('animation_length') or max((c.length() for d in chans.values() for c in d.values()), default=0)
        if not length:
            length = anim_time_period([e for d in chans.values() for c in d.values() for e in c.exprs if isinstance(e, str)])
        n = max(1, round(length * FPS))
        times = np.array([i / FPS for i in range(n + 1)], np.float32)
        ti = acc(times, 5126, 'SCALAR', None, True)
        samplers, channels, t0 = [], [], None
        for bname, d in chans.items():
            b = by_name[bname.lower()]
            ts, qs, ss = [], [], []
            for t in times:
                t = float(t)
                r = d['rotation'].at(t) if 'rotation' in d else np.zeros(3)
                p = d['position'].at(t) if 'position' in d else np.zeros(3)
                s = d['scale'].at(t) if 'scale' in d else np.ones(3)
                q = quat(F3 @ euler(b.rot + np.array([-r[0], -r[1], r[2]])) @ F3)
                if qs and sum(x * y for x, y in zip(q, qs[-1])) < 0:
                    q = tuple(-v for v in q)
                qs.append(q)
                ts.append(F3 @ (rest_t[bname] + np.array([-p[0], p[1], p[2]])))
                ss.append(np.full(3, 1e-4) if bname in hidden else np.maximum(np.abs(s), 1e-5) * np.sign(np.where(s == 0, 1, s)))
            rest = {'translation': F3 @ rest_t[bname], 'rotation': np.array(quat(F3 @ euler(b.rot) @ F3)),
                    'scale': np.ones(3)}
            for path, arr, typ in (('translation', np.array(ts, np.float32), 'VEC3'),
                                   ('rotation', np.array(qs, np.float32), 'VEC4'),
                                   ('scale', np.array(ss, np.float32), 'VEC3')):
                # size: skip channels that never leave the rest pose, and write constant ones as a single key
                if np.allclose(arr, arr[0], atol=1e-5):
                    r0 = rest[path]
                    if np.allclose(arr[0], r0, atol=1e-5) or (path == 'rotation' and np.allclose(arr[0], -r0, atol=1e-5)):
                        continue
                    if t0 is None:
                        t0 = acc(np.zeros(1, np.float32), 5126, 'SCALAR', None, True)
                    samplers.append({'input': t0, 'output': acc(arr[:1], 5126, typ), 'interpolation': 'STEP'})
                else:
                    samplers.append({'input': ti, 'output': acc(arr, 5126, typ), 'interpolation': 'LINEAR'})
                channels.append({'sampler': len(samplers) - 1, 'target': {'node': node_of[bname], 'path': path}})
        if channels:
            gl_anims.append({'name': clip, 'samplers': samplers, 'channels': channels})
        report['clips'][clip] = {'source': key, 'length_s': round(n / FPS, 3), 'bones': len(chans)}

    for nd in nodes:
        if 'children' in nd and not nd['children']:
            del nd['children']
    g = {
        'asset': {'version': '2.0', 'generator': 'PixelPebbles convert.py',
                  'copyright': 'Model and animations from Cobblemon (CC BY-NC 3.0 / MPL-2.0, see LICENSE); converted.'},
        'scene': 0, 'scenes': [{'name': root_name, 'nodes': [0]}], 'nodes': nodes,
        'meshes': [{'name': root_name, 'primitives': [prim]}],
        'skins': [{'name': root_name, 'joints': [node_of[b.name] for b in joints],
                   'inverseBindMatrices': acc(np.array(ibm, np.float32), 5126, 'MAT4')}],
        'materials': [{'name': root_name, 'pbrMetallicRoughness': {'metallicFactor': 0, 'roughnessFactor': 1},
                       'alphaMode': 'MASK', 'alphaCutoff': 0.5, 'doubleSided': True}],
    }
    if gl_anims:
        g['animations'] = gl_anims
    g['bufferViews'], g['accessors'] = views, accs
    while len(bin_) % 4:
        bin_.append(0)
    g['buffers'] = [{'byteLength': len(bin_)}]
    js = json.dumps(g, separators=(',', ':')).encode()
    js += b' ' * (-len(js) % 4)
    data = (struct.pack('<III', 0x46546C67, 2, 28 + len(js) + len(bin_)) + struct.pack('<II', len(js), 0x4E4F534A)
            + js + struct.pack('<II', len(bin_), 0x004E4942) + bytes(bin_))
    open(out_path, 'wb').write(data)
    p = np.array(pos)
    report.update(min=p.min(0).round(3).tolist(), max=p.max(0).round(3).tolist(), texture_size=[W, H])
    return report


def main():
    ap = argparse.ArgumentParser(description='Convert one Cobblemon model folder to a skinned glb.')
    ap.add_argument('folder', help='dex folder, e.g. 0001_bulbasaur')
    ap.add_argument('--cobblemon', default='./cobblemon', help='Cobblemon clone (default ./cobblemon)')
    ap.add_argument('--out', help='output folder (default ./out/<folder>)')
    a = ap.parse_args()
    import kposer
    kposer.set_root(a.cobblemon)
    assets, folder = f'{a.cobblemon}/{ASSETS_SUBDIR}', a.folder
    out = a.out or f'./out/{folder}'
    os.makedirs(out, exist_ok=True)
    br = f'{assets}/bedrock/pokemon'
    resolver = sorted(glob.glob(f'{br}/resolvers/{folder}/*.json'))[0]
    rv = json.load(open(resolver, encoding='utf-8'))
    base = rv['variations'][0]
    model_file = base['model'].split(':')[1].replace('.geo', '') + '.geo.json'
    geo = glob.glob(f'{br}/models/{folder}/{model_file}')[0]
    poser = f'{br}/posers/{folder}/{base["poser"].split(":")[1]}.json'
    anims = glob.glob(f'{br}/animations/{folder}/*.animation.json')
    name = model_file.replace('.geo.json', '')
    rep = build(geo, anims, poser, f'{out}/{name}.glb')
    rep['model'] = geo.replace('\\', '/').split('assets/cobblemon/')[-1]
    rep['textures'] = {v['aspects'][0] if v['aspects'] else 'base': v['texture'] for v in rv['variations'] if 'texture' in v}
    rep['molang_failures'] = molang_failures
    json.dump(rep, open(f'{out}/{name}.report.json', 'w'), indent=1)
    print(json.dumps(rep, indent=1))


if __name__ == '__main__':
    main()
