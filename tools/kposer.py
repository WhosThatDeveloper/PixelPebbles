"""kposer.py: read a Cobblemon Kotlin poser (XxxModel.kt) into the same dict shape as a JSON poser.

Only what convert.clips_from_poser needs: per pose its poseTypes, isBattle, isTouchingWater/isUnderWater,
a _special flag for other conditions, and animations as "q.look('<head>')" / "q.bedrock('<group>', '<name>')".

Usage: uv run python -I tools/kposer.py <poser id e.g. cobblemon:raticate_alolan, or a .kt path> [--cobblemon ./cobblemon]
"""
import glob, os, re

POSE_SETS = {
    'ALL_POSES': {'STAND', 'WALK', 'SLEEP', 'HOVER', 'FLY', 'FLOAT', 'SWIM', 'GLIDE', 'SHOULDER_LEFT',
                  'SHOULDER_RIGHT', 'PROFILE', 'PORTRAIT', 'OPEN', 'NONE'},
    'FLYING_POSES': {'FLY', 'HOVER'}, 'SWIMMING_POSES': {'SWIM', 'FLOAT'}, 'STANDING_POSES': {'STAND', 'WALK'},
    'SHOULDER_POSES': {'SHOULDER_LEFT', 'SHOULDER_RIGHT'}, 'UI_POSES': {'PROFILE', 'PORTRAIT'},
    'MOVING_POSES': {'WALK', 'SWIM', 'FLY'}, 'STATIONARY_POSES': {'STAND', 'FLOAT', 'HOVER'},
    'NO_GRAV_POSES': {'FLY', 'HOVER', 'SWIM'},
}
KOTLIN_SUBDIR = 'common/src/main/kotlin/com/cobblemon/mod/common/client/render/models/blockbench/pokemon'
KDIR = f'./cobblemon/{KOTLIN_SUBDIR}'


def set_root(cobblemon):
    """Point find() at the Kotlin posers of the Cobblemon clone at `cobblemon`."""
    global KDIR, _index
    KDIR, _index = f'{cobblemon}/{KOTLIN_SUBDIR}', None


def _norm(s):
    return re.sub(r'[^a-z0-9]', '', s.lower())


_index = None


def find(poser_id):
    """cobblemon:raticate_alolan -> .../RaticateAlolanModel.kt (matched on letters and digits only)."""
    global _index
    if _index is None:
        _index = {_norm(os.path.basename(f)[:-len('Model.kt')]): f for f in glob.glob(f'{KDIR}/**/*Model.kt',
                                                                                        recursive=True)}
    return _index.get(_norm(poser_id.split(':', 1)[-1]))


def _balanced(s, i):
    """s[i] == '(' -> index just past its matching ')'."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] == '(':
            depth += 1
        elif s[j] == ')':
            depth -= 1
            if depth == 0:
                return j + 1
    return len(s)


def _args(body):
    """Split a call's argument text on top-level commas into {name: text}."""
    out, depth, cur = [], 0, ''
    for ch in body:
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        if ch == ',' and depth == 0:
            out.append(cur)
            cur = ''
        else:
            cur += ch
    out.append(cur)
    d = {}
    for a in out:
        m = re.match(r'\s*(\w+)\s*=\s*(.*)', a, re.S)
        if m:
            d[m.group(1)] = m.group(2).strip()
    return d


def _pose_types(expr):
    res, op = set(), '+'
    for tok in re.findall(r'setOf\([^)]*\)|[+-]|(?:PoseType\.)?[A-Z_]+', expr):
        if tok in '+-':
            op = tok
            continue
        if tok.startswith('setOf'):
            items = set(re.findall(r'[A-Z_]{2,}', tok[5:]))
            val = set().union(*[POSE_SETS.get(x, {x}) for x in items]) if items else set()
        else:
            name = tok.split('.')[-1]
            val = POSE_SETS.get(name, {name})
        res = res | val if op == '+' else res - val
    return sorted(res)


def _condition(text):
    """{ it.isBattling && !it.isInWater } -> flags; anything else marks the pose special."""
    body = text.strip()[1:-1].strip() if text.strip().startswith('{') else text
    flags = {}
    if '||' in body:
        return {'_special': True}
    for term in [t.strip() for t in body.split('&&') if t.strip()]:
        m = re.fullmatch(r'(!?)\s*it\.(isBattling|isInWater|isUnderWater|isTouchingWater)', term)
        if not m:
            flags['_special'] = True
            continue
        val = not m.group(1)
        key = {'isBattling': 'isBattle', 'isInWater': 'isTouchingWater'}.get(m.group(2), m.group(2))
        flags[key] = val
    return flags


def parse(path):
    src = open(path, encoding='utf-8').read()
    src = re.sub(r'//[^\n]*', '', src)
    m = re.search(r'override\s+val\s+head\s*=\s*getPart\("([^"]+)"\)', src)
    head = m.group(1) if m else None
    parts = dict(re.findall(r'\bval\s+(\w+)\s*(?::\s*\w+\s*)?=\s*getPart\(\s*"([^"]+)"\s*\)', src))
    poses = {}
    for i, mm in enumerate(re.finditer(r'registerPose\s*\(', src)):
        start = mm.end() - 1
        a = _args(src[start + 1:_balanced(src, start) - 1])
        name = a.get('poseName', f'pose{i}').strip('"')
        if 'poseTypes' in a:
            types = _pose_types(a['poseTypes'])
        elif 'poseType' in a:
            types = _pose_types(a['poseType'])
        else:
            types = []
        pose = {'poseTypes': types}
        if 'condition' in a:
            pose.update(_condition(a['condition']))
        anims = []
        at = a.get('animations', '')
        if head and re.search(r'\b(singleBoneLook|bedrockLook)\b', at):
            anims.append(f"q.look('{head}')")
        for g, n in re.findall(r'\bbedrock\(\s*"([^"]+)"\s*,\s*"([^"]+)"', at):
            anims.append(f"q.bedrock('{g}', '{n}')")
        pose['animations'] = anims
        tp = []  # x.createTransformation().withVisibility(visibility = false): parts this pose hides
        for v, vis in re.findall(r'\b(\w+)\s*\.createTransformation\(\)\s*\.withVisibility\(\s*(?:visibility\s*=\s*)?(true|false)',
                                 a.get('transformedParts', '')):
            if v in parts:
                tp.append({'part': parts[v], 'isVisible': vis == 'true'})
        if tp:
            pose['transformedParts'] = tp
        poses[name if name not in poses else f'{name}_{i}'] = pose
    return {'poses': poses, '_kotlin': os.path.basename(path)}


if __name__ == '__main__':
    import argparse, json
    ap = argparse.ArgumentParser(description='Print a Kotlin poser as JSON.')
    ap.add_argument('poser', help='poser id (cobblemon:raticate_alolan) or a path to a *Model.kt file')
    ap.add_argument('--cobblemon', default='./cobblemon', help='Cobblemon clone (default ./cobblemon)')
    a = ap.parse_args()
    set_root(a.cobblemon)
    print(json.dumps(parse(find(a.poser) or a.poser), indent=1))
