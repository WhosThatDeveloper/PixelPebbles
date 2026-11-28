"""make_datapack.py: build the PixelPebbles datapack from YOUR OWN copy of Pixelmon.

Usage: python tools/make_datapack.py --pixelmon <Pixelmon mod jar> [--pixelmon <your datapack> ...]
                                     [--pack ./out/PixelPebbles-resourcepack.zip] [--out ./out]

PixelPebbles does not ship Pixelmon's species data. This script reads it from the Pixelmon jar you already have,
adds two palettes, `cobblemon` and `cobblemon_shiny`, to the base form of every species in the resource pack's
manifest, and writes <out>/PixelPebbles-datapack.zip (pack_format 48, Minecraft 1.21.1) with
data/pixelmon/species/<same file name>.json. The stock palettes stay as they are.

Already using datapacks that change species files? Give --pixelmon more than once: the jar first, then each datapack
(zip or folder) in the order they load, lowest first. A later file replaces an earlier one of the same name, just as
in game, and the palettes are added on top of the result, so those changes are kept. Put PixelPebbles above them in
the load order, and run this again whenever they change.

--pack can be the resource pack zip, an extracted copy of it, or its pixelpebbles_manifest.json.
Needs only the Python standard library.
"""
import argparse, itertools, json, os, re, sys, zipfile

PACK_NAME = 'PixelPebbles-datapack.zip'
MANIFEST = 'pixelpebbles_manifest.json'
SPECIES = 'data/pixelmon/species'
ROTATE = [0.0, 0.0, 3.14159]  # glb is Y up, front +Z: cancels the renderer's scale(-s, -s, s)
HEAD_DEFAULT = {'maximum_yaw': 15, 'minimum_yaw': -15, 'maximum_pitch': 50, 'minimum_pitch': -50}


def read_species(path):
    """{file name: raw bytes} of the species JSONs in a mod jar, a datapack zip or a folder. Also finds them one
    folder down (a zip of a datapack's folder, or a world's datapacks/<name>/)."""
    out = {}
    if os.path.isfile(path):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if re.fullmatch(rf'(?:[^/]+/)?{SPECIES}/[^/]+\.json', n)]
            top = sorted({n.rsplit('/', 1)[0] for n in names}, key=len)[:1]  # one pack per zip
            for n in names:
                if n.rsplit('/', 1)[0] in top:
                    out[n.rsplit('/', 1)[1]] = z.read(n)
    elif os.path.isdir(path):
        cands = [os.path.join(path, *SPECIES.split('/')), path]
        cands += [os.path.join(path, c, *SPECIES.split('/')) for c in sorted(os.listdir(path))]
        d = next((c for c in cands if os.path.isdir(c) and any(f.endswith('.json') for f in os.listdir(c))), None)
        for f in sorted(os.listdir(d)) if d else []:
            if f.endswith('.json'):
                out[f] = open(os.path.join(d, f), 'rb').read()
    if not out:
        raise SystemExit(f'no {SPECIES}/*.json found in {path}: pass the Pixelmon mod jar, or a folder containing '
                         f'{SPECIES}')
    return out


def read_manifest(path):
    if os.path.isfile(path) and path.endswith('.json'):
        return json.load(open(path, encoding='utf-8'))
    if os.path.isfile(path):
        with zipfile.ZipFile(path) as z:
            return json.loads(z.read(MANIFEST).decode('utf-8'))
    if os.path.isfile(os.path.join(path, MANIFEST)):
        return json.load(open(os.path.join(path, MANIFEST), encoding='utf-8'))
    raise SystemExit(f'no {MANIFEST} in {path}: run tools/build_resourcepack.py first, or pass --pack')


GENDER_KEYS = ('genderProperties', 'gender_properties')
# Cobblemon aspect sets whose Pixelmon form name can't be worked out from the aspects themselves
FORM_ALIASES = {(128, ('paldean',)): 'paldean_combat'}  # Cobblemon's plain Paldean Tauros is the Combat Breed
_SUFFIXES = ('-form', '-forme', '-cloak', '-breed', '-sea', '-mode', '-style', '-pattern', '-flower', '-striped')
_PREFIXES = ('pumpkin-size-', 'size-', 'character-')
_SYMBOLS = {'!': 'exclamation', '?': 'question'}  # Unown


def _norm(x):
    return re.sub(r'[^a-z0-9]', '', x.lower())


def _trim(a):
    for p in _PREFIXES:
        if a.startswith(p):
            a = a[len(p):]
    for s in _SUFFIXES:
        if a.endswith(s):
            a = a[:-len(s)]
    return _SYMBOLS.get(a, a)


def find_form(d, dex, aspects):
    """The Pixelmon form for a set of Cobblemon aspects (female already taken out), or None."""
    forms = d.get('forms', [])
    if not forms:
        return None
    if not aspects:  # Cobblemon's default look: Pixelmon's base form, or its first (plant Burmy, west Shellos...)
        return next((f for f in forms if f.get('name') in ('base', '')), forms[0])
    by_name = {_norm(f.get('name', '')): f for f in forms}
    alias = FORM_ALIASES.get((dex, tuple(sorted(aspects))))
    if alias:
        return by_name.get(_norm(alias))
    for perm in itertools.permutations(sorted(aspects)):
        for parts in (perm, tuple(_trim(x) for x in perm)):
            f = by_name.get(_norm('_'.join(parts)))
            if f is not None:
                return f
    return None


def _gender_list(form):
    for k in GENDER_KEYS:
        if k in form:
            return form[k]
    return None


def _palettes(gp, v, name='cobblemon', like=None):
    """The <name> / <name>_shiny palettes for one gender entry, built on its stock palettes: `like`, else none (and
    `like`shiny, else shiny, for the shiny one), so they keep the stock tags (shiny) and sounds."""
    pals = gp.get('palettes') or []
    if not pals:
        return []
    by_name = {p.get('name'): p for p in pals}
    out = []
    for pname, aspect, stocks in ((name, 'base', (like, 'none')),
                                  (f'{name}_shiny', 'shiny', (like and like + 'shiny', 'shiny'))):
        if aspect not in v['textures']:
            continue
        stock = next((by_name[n] for n in stocks if n in by_name), None) or by_name.get('none') or pals[0]
        pal = {k: json.loads(json.dumps(x)) for k, x in stock.items() if k != 'models'}
        pal['name'] = pname
        if v.get('look_bone'):
            hp = pal.get('head_properties', dict(HEAD_DEFAULT))
            hp['head_bone_name'] = v['look_bone']
            pal['head_properties'] = hp

        def model(path):
            m = {'model_type': 'pixelmon:assimp', 'model': path, 'texture': v['textures'][aspect],
                 'scale': v['scale'], 'rotate_angle': ROTATE}
            if aspect in v.get('glow', {}):
                m['emissive'] = v['glow'][aspect]  # drawn again at full brightness (Pixelmon's emissive textures)
            return m
        pal['models'] = []
        if v.get('battle_model'):  # the first predicate that matches wins: in battle, the battle-stance model
            pal['models'].append({'model_predicate': {'type': 'pixelmon:battle'}, 'models': [model(v['battle_model'])]})
        pal['models'].append({'model_predicate': {'type': 'pixelmon:always'}, 'models': [model(v['model'])]})
        out.append(pal)
    return out


def extra_name(aspects):
    """Palette name for a Cobblemon variant that has no Pixelmon form (flower colours, tree types, sizes...)."""
    return 'cobblemon_' + '_'.join(re.sub(r'[^a-z0-9]+', '_', _trim(x.lower())).strip('_') for x in sorted(aspects))


def _stock_like(gp, aspects):
    """A stock palette this variant matches, e.g. Pixelmon's blue Flabebe palette for Cobblemon's flower-blue."""
    names = {p.get('name') for p in gp.get('palettes') or []}
    for x in sorted(aspects):
        for cand in (_trim(x), *x.split('-')):
            if _norm(cand) in names:
                return _norm(cand)
    return None


def apply_species(d, entry):
    """Add the variants of one manifest entry to a Pixelmon species. Returns (mapped labels, unmapped labels).
    A variant with a matching Pixelmon form becomes that form's cobblemon palettes; one without (a Cobblemon-only
    cosmetic variant) becomes extra cobblemon_<aspects> palettes on the base form."""
    slots, mapped, unmapped = {}, [], []
    forms = d.get('forms', [])
    # Cobblemon's default look is Pixelmon's base form, or else the first form no other variant claims (west Shellos,
    # core Minior: Pixelmon lists east and meteor first)
    claimed = {id(f) for v in entry['variants'] if set(v['aspects']) - {'female'}
               for f in [find_form(d, entry['dex'], set(v['aspects']) - {'female'})] if f is not None}
    base_form = (next((f for f in forms if f.get('name') in ('base', '')), None)
                 or next((f for f in forms if id(f) not in claimed), None) or (forms[0] if forms else None))
    for v in entry['variants']:
        aspects = set(v['aspects'])
        female = 'female' in aspects
        aspects.discard('female')
        label = '+'.join(v['aspects']) or 'base'
        form, name = (find_form(d, entry['dex'], aspects) if aspects else base_form), 'cobblemon'
        if form is None and base_form is not None:
            form, name = base_form, extra_name(aspects)
        if form is None or _gender_list(form) is None:
            unmapped.append(label)
            continue
        slot = slots.setdefault(id(form), (form, {}))[1]
        key = (name, female)
        if key in slot:
            unmapped.append(f'{label} ({form.get("name")!r} already has {name})')
            continue
        slot[key] = (v, aspects)
        mapped.append(f'{label} -> {form.get("name") or "base"}' + (f' palette {name}' if name != 'cobblemon' else '')
                      + (' (female)' if female else ''))
    for form, slot in slots.values():
        gps = _gender_list(form)
        if any(f for _, f in slot) and not any(str(g.get('gender', '')).upper() == 'FEMALE' for g in gps):
            # Pixelmon uses an exact gender match before ALL, so a FEMALE copy of the ALL entry gives females their
            # own model and changes nothing else
            src = next((g for g in gps if str(g.get('gender', 'ALL')).upper() in ('ALL', 'NONE')), gps[0])
            clone = json.loads(json.dumps(src))
            clone['gender'] = 'FEMALE'
            gps.append(clone)
        for g in gps:
            is_f = str(g.get('gender', '')).upper() == 'FEMALE'
            stock = [p for p in g.get('palettes', []) if not str(p.get('name', '')).startswith('cobblemon')]
            g['palettes'] = stock
            for name in dict.fromkeys(n for n, _ in slot):
                pick = slot.get((name, True)) if is_f else None
                v, aspects = pick or slot.get((name, False)) or (None, None)
                if v is not None:
                    like = _stock_like(g, aspects) if name != 'cobblemon' else None
                    g['palettes'] = g['palettes'] + _palettes({'palettes': stock}, v, name, like)
    return mapped, unmapped


def main():
    ap = argparse.ArgumentParser(description='Build the PixelPebbles datapack from your own Pixelmon jar.')
    ap.add_argument('--pixelmon', required=True, action='append',
                    help=f'the Pixelmon mod jar (or a folder containing {SPECIES}). Give it again for each datapack '
                         'of yours that changes species files, in load order, lowest first')
    ap.add_argument('--pack', default='./out/PixelPebbles-resourcepack.zip',
                    help='the resource pack zip, its extracted folder, or its manifest '
                         '(default ./out/PixelPebbles-resourcepack.zip)')
    ap.add_argument('--out', default='./out', help='where to write the zip (default ./out)')
    ap.add_argument('--verbose', action='store_true', help='list how every variant was mapped')
    a = ap.parse_args()
    species = {}
    for i, src in enumerate(a.pixelmon):
        layer = read_species(src)
        replaced = sum(1 for f in layer if f in species)
        species.update(layer)
        print(f'{src}: {len(layer)} species files' + (f', {replaced} replacing earlier ones' if i else ''))
    manifest = read_manifest(a.pack)
    by_dex = {}
    for fn in species:
        m = re.match(r'(\d+)_', fn)
        if m:
            by_dex.setdefault(int(m.group(1)), fn)
    out_files, done, missing = {}, [], []
    for folder, entry in sorted(manifest['species'].items()):
        fn = by_dex.get(entry['dex'])
        if fn is None:
            missing.append(f'{folder} (no Pixelmon species #{entry["dex"]})')
            continue
        path = f'{SPECIES}/{fn}'
        if path in out_files:
            missing.append(f'{folder} (#{entry["dex"]} already taken by another folder)')
            continue
        d = json.loads(species[fn].decode('utf-8-sig'))
        mapped, unmapped = apply_species(d, entry)
        if not mapped:
            missing.append(f'{folder} (no variant matches a Pixelmon form: {", ".join(unmapped)})')
            continue
        out_files[path] = json.dumps(d, indent=1, ensure_ascii=False).encode('utf-8')
        done.append(d.get('name', fn))
        if a.verbose or unmapped:
            print(f'  {folder}: ' + '; '.join(mapped) + (f'  | not mapped: {", ".join(unmapped)}' if unmapped else ''))
    out_files['pack.mcmeta'] = json.dumps({'pack': {'pack_format': 48, 'description': 'PixelPebbles: Cobblemon '
                                                    'palettes for Pixelmon'}}, indent=1).encode()
    os.makedirs(a.out, exist_ok=True)
    out = os.path.join(a.out, PACK_NAME)
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for name in sorted(out_files, key=lambda n: (n != 'pack.mcmeta', n)):
            z.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), out_files[name], zipfile.ZIP_DEFLATED)
    print(f'{len(done)} species with cobblemon palettes -> {out}')
    for m in missing:
        print(f'  skipped {m}')
    if done:
        print(f'In game, try: /pokespawn {done[0]} palette:cobblemon')


if __name__ == '__main__':
    sys.exit(main())
