"""build_resourcepack.py: package batch.py output as a Minecraft resource pack for Pixelmon.

Usage: uv run --with numpy --with pillow python -I tools/build_resourcepack.py [--batch ./out/batch]
                                                       [--cobblemon ./cobblemon] [--out ./out]
Writes <out>/PixelPebbles-resourcepack.zip:
  pack.mcmeta                                          pack_format 34 (Minecraft 1.21.1)
  pixelpebbles_manifest.json                           per species folder: its variants (aspects, models, textures,
                                                       glow textures, scale, look bone, clips)
  CREDITS.md, licenses/                                credits, the licence per species, the licence texts
  assets/pixelpebbles/textures/pokemon/<folder>/       models (<name>_<hash>.glb, plus a battle model), textures,
                                                       and Cobblemon's `license` file

Variants follow Cobblemon's resolvers: every combination of aspects that changes the model, texture or layers
(female, alolan, galarian, hisuian, paldean, seasonal and other forms; cosmetic items are left out), each with its
shiny version. Layers are baked in: plain ones into the texture, glowing (emissive) ones into the texture and into a
separate glow texture that Pixelmon draws at full brightness. `alpha_eyes` layers are skipped: Cobblemon only shows
them on alpha Pokemon. make_datapack.py maps the variants onto Pixelmon's forms and genders.
"""
import argparse, glob, hashlib, io, json, os, re, sys, zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batch  # noqa: E402
import convert  # noqa: E402

NS = 'pixelpebbles'
PACK_NAME = 'PixelPebbles-resourcepack.zip'
MANIFEST = 'pixelpebbles_manifest.json'
MODEL_K = 1.3  # Pixelmon graphics.yml scale-models-up factor (default on)
CC = 'CC-BY-NC-3.0'
MPL = 'MPL-2.0'
LICENSE_NAMES = {CC: 'Creative Commons Attribution-NonCommercial 3.0 Unported (CC BY-NC 3.0)',
                 MPL: 'Mozilla Public License 2.0 (MPL-2.0)'}
COBBLEMON_URL = 'https://gitlab.com/cable-mc/cobblemon'
COSMETIC = re.compile(r'^cosmetic_item-')
SKIP_LAYERS = {'alpha_eyes'}  # Cobblemon draws these only on alpha Pokemon


def variations(br, folder):
    """Every variation of a folder's resolvers in Cobblemon's order (resolver `order`, then file name), and the
    species id."""
    rvs = [(json.load(open(f, encoding='utf-8')), f) for f in glob.glob(f'{br}/resolvers/{folder}/*.json')]
    rvs.sort(key=lambda x: (x[0].get('order', 0), x[1]))
    species = rvs[0][0].get('species') if rvs else None
    return [v for rv, _ in rvs for v in rv.get('variations', [])], species


def resolve(vs, aspects):
    """What Cobblemon shows for a set of aspects: every variation whose aspects it has, later ones winning; layers
    merge by name."""
    out = {'model': None, 'poser': None, 'texture': None, 'layers': {}}
    for v in vs:
        if set(v.get('aspects', [])) <= aspects:
            for k in ('model', 'poser', 'texture'):
                if k in v:
                    out[k] = v[k]
            for layer in v.get('layers') or []:
                out['layers'][layer.get('name') or ''] = layer
    return out


def base_sets(vs):
    """The aspect sets worth a variant: none, plus each set (without shiny) that changes the model, texture or
    layers."""
    sets = {frozenset()}
    for v in vs:
        a = frozenset(v.get('aspects', [])) - {'shiny'}
        if a and not any(COSMETIC.match(x) for x in a) and any(k in v for k in ('model', 'texture', 'layers')):
            sets.add(a)
    return sorted(sets, key=lambda s: (len(s), sorted(s)))


def frame0(t):
    """A texture location; an animated texture ({frames, fps, loop}) gives its first frame."""
    if isinstance(t, dict):
        t = (t.get('frames') or [None])[0]
    return t if isinstance(t, str) else None


def png_bytes(img):
    buf = io.BytesIO()
    img.save(buf, 'PNG', optimize=True)  # Pillow writes no metadata chunks unless asked
    return buf.getvalue()


class Textures:
    """Bakes resolved variants into textures, keeping each distinct result once."""

    def __init__(self, assets):
        self.assets, self.cache = assets, {}

    def path(self, loc):
        p = f'{self.assets}/textures/{loc.split("textures/", 1)[1]}' if loc and 'textures/' in loc else None
        return p if p and os.path.isfile(p) else None

    def bake(self, res):
        """(texture png bytes, glow png bytes or None, source stem) for a resolved variant, or None."""
        base_path = self.path(frame0(res['texture']))
        if not base_path:
            return None
        layers = [layer for name, layer in res['layers'].items()
                  if name not in SKIP_LAYERS and layer.get('enabled', True) is not False
                  and self.path(frame0(layer.get('texture')))]
        stem = os.path.basename(base_path)[:-4]
        key = (base_path, json.dumps(layers, sort_keys=True))
        if key in self.cache:
            return self.cache[key]
        if not layers:
            out = (open(base_path, 'rb').read(), None, stem)
        else:
            from PIL import Image
            base = Image.open(base_path).convert('RGBA')
            glow = None
            for layer in layers:
                img = Image.open(self.path(frame0(layer['texture']))).convert('RGBA')
                if img.size != base.size:
                    img = img.resize(base.size, Image.NEAREST)
                # glowing layers go into the texture too, so they still show when Pixelmon's glow is off or far away
                base = Image.alpha_composite(base, img)
                if layer.get('emissive'):
                    glow = img if glow is None else Image.alpha_composite(glow, img)
            out = (png_bytes(base), png_bytes(glow) if glow is not None else None, stem)
        self.cache[key] = out
        return out


def license_file(geo_path, models_dir):
    """The nearest Cobblemon `license` file: the model's own folder, a folder above it, or models/ itself
    (Cobblemon has one at the top of models/, so in practice every model is CC BY-NC 3.0)."""
    d = os.path.dirname(os.path.abspath(geo_path))
    top = os.path.abspath(models_dir)
    while len(d) >= len(top) and d.startswith(top):
        for name in ('license', 'LICENSE', 'license.txt', 'LICENSE.txt'):
            if os.path.isfile(os.path.join(d, name)):
                return os.path.join(d, name)
        d = os.path.dirname(d)
    return None


def main():
    ap = argparse.ArgumentParser(description='Build the PixelPebbles resource pack from batch.py output.')
    ap.add_argument('--batch', default='./out/batch', help='batch.py output folder (default ./out/batch)')
    ap.add_argument('--cobblemon', default='./cobblemon', help='Cobblemon clone (default ./cobblemon)')
    ap.add_argument('--out', default='./out', help='where to write the zip (default ./out)')
    a = ap.parse_args()
    batch.configure(a.cobblemon, a.batch)
    br = batch.BR
    assets = f'{a.cobblemon}/{convert.ASSETS_SUBDIR}'
    species_dir = f'{a.cobblemon}/{convert.SPECIES_SUBDIR}'
    summary_path = f'{a.batch}/summary.json'
    if not os.path.isfile(summary_path):
        raise SystemExit(f'no {summary_path}: run tools/batch.py first')
    results = json.load(open(summary_path, encoding='utf-8'))['results']
    by_folder = {}
    for r in results:
        by_folder.setdefault(r['folder'], []).append(r)
    species_files = {os.path.basename(f)[:-5]: f for f in glob.glob(f'{species_dir}/**/*.json', recursive=True)}

    textures = Textures(assets)
    files = {}  # path in zip -> bytes
    manifest, credits_rows, skipped = {}, [], []
    cc_text = mpl_text = None

    def put(dst, stem, data, ext):
        """Store bytes under a content-hashed name (the client caches by path) and return its resource location."""
        name = f'{stem}_{hashlib.sha1(data).hexdigest()[:8]}.{ext}'
        files[f'{dst}/{name}'] = data
        return f'{NS}:pokemon/{dst.rsplit("/", 1)[1]}/{name}'

    for folder in sorted(by_folder):
        vs, species_id = variations(br, folder)
        results_by = {(x['model'], x['poser']): x for x in by_folder[folder]}
        dst = f'assets/{NS}/textures/pokemon/{folder}'
        species = (species_id or f'cobblemon:{folder.split("_", 1)[1]}').split(':', 1)[1]
        cob = json.load(open(species_files[species], encoding='utf-8')) if species in species_files else {}
        variants, seen, lic, notes = [], set(), None, []
        for aspects in base_sets(vs):
            label = '+'.join(sorted(aspects)) or 'base'
            rn, rs = resolve(vs, aspects), resolve(vs, aspects | {'shiny'})
            if not rn['model']:
                continue
            r = results_by.get((rn['model'], rn['poser']))
            if r is None or not r.get('ok'):
                notes.append(f'{label}: {(r or {}).get("error", "model not converted")}')
                continue
            tn = textures.bake(rn)
            if tn is None:
                notes.append(f'{label}: no texture')
                continue
            mname = r['glb'].rsplit('/', 1)[1][:-4]
            model = put(dst, mname, open(f'{a.batch}/{r["glb"]}', 'rb').read(), 'glb')
            battle = None
            if r.get('battle_glb'):
                battle = put(dst, mname + '_battle', open(f'{a.batch}/{r["battle_glb"]}', 'rb').read(), 'glb')
            tex, glow = {'base': put(dst, tn[2], tn[0], 'png')}, {}
            if tn[1]:
                glow['base'] = put(dst, tn[2] + '_glow', tn[1], 'png')
            ts = textures.bake(rs)
            if ts and ts[:2] != tn[:2]:
                tex['shiny'] = put(dst, ts[2], ts[0], 'png')
                if ts[1]:
                    glow['shiny'] = put(dst, ts[2] + '_glow', ts[1], 'png')
            scale = cob.get('baseScale', 1.0)
            for form in cob.get('forms', []):  # Cobblemon forms can have their own size
                if form.get('aspects') and set(form['aspects']) <= aspects and 'baseScale' in form:
                    scale = form['baseScale']
            v = {'model': model, 'battle_model': battle, 'textures': tex, 'glow': glow,
                 'scale': round(scale / MODEL_K, 4),  # Cobblemon size: 1 unit = 1/16 block * baseScale
                 'look_bone': r.get('look'),
                 'clips': [k for k, c in r['clips'].items() if not str(c).startswith('missing')]}
            key = json.dumps(v, sort_keys=True)
            if key in seen:  # looks the same as a smaller aspect set: nothing more to map
                continue
            seen.add(key)
            variants.append({'aspects': sorted(aspects), **v})
            if lic is None:
                geo = glob.glob(f'{br}/models/**/{rn["model"].split(":", 1)[1].replace(".geo", "")}.geo.json',
                                recursive=True)
                lic = license_file(geo[0], f'{br}/models') if geo else None
        if not variants or variants[0]['aspects']:
            for k in [k for k in files if k.startswith(dst + '/')]:
                del files[k]
            skipped.append((folder, notes[0] if notes else 'no base variant'))
            continue
        if lic:
            files[f'{dst}/license'] = open(lic, 'rb').read()
            cc_text = cc_text or files[f'{dst}/license']
        manifest[folder] = {'dex': int(folder.split('_', 1)[0]), 'species': species, 'name': cob.get('name', species),
                            'license': CC if lic else MPL, 'variants': variants}
        credits_rows.append((folder, cob.get('name', species), CC if lic else MPL))
        print(f'{folder}: {len(variants)} variant(s): ' + ', '.join('+'.join(v['aspects']) or 'base' for v in variants)
              + (f'  [not packed: {"; ".join(notes)}]' if notes else ''))

    mpl_src = f'{a.cobblemon}/LICENSE'
    if os.path.isfile(mpl_src):
        mpl_text = open(mpl_src, 'rb').read()
    if cc_text is None:  # no packed model had one: take any Cobblemon licence file for the text
        any_lic = glob.glob(f'{br}/models/**/license', recursive=True)
        cc_text = open(any_lic[0], 'rb').read() if any_lic else None
    if cc_text:
        files['licenses/CC-BY-NC-3.0.txt'] = cc_text
    if mpl_text:
        files['licenses/MPL-2.0.txt'] = mpl_text
    files['pack.mcmeta'] = json.dumps({'pack': {'pack_format': 34, 'description': 'PixelPebbles: Cobblemon models '
                                                'for Pixelmon'}}, indent=1).encode()
    files[MANIFEST] = json.dumps({'namespace': NS, 'species': manifest}, indent=1,
                                 ensure_ascii=False).encode('utf-8')
    files['CREDITS.md'] = credits(credits_rows).encode('utf-8')

    os.makedirs(a.out, exist_ok=True)
    out = f'{a.out}/{PACK_NAME}'
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files, key=lambda n: (n != 'pack.mcmeta', n)):
            z.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), files[name], zipfile.ZIP_DEFLATED)
    print(f'{len(manifest)} species packed, {len(skipped)} skipped -> {out}')
    for folder, why in skipped:
        print(f'  skipped {folder}: {why}')


def credits(rows):
    buf = io.StringIO()
    w = buf.write
    w('# Credits\n\n')
    w(f'The models, animations and textures in this pack come from [Cobblemon]({COBBLEMON_URL}), made by the '
      'Cobblemon team and contributors, and were converted to glb by PixelPebbles. Thank you!\n\n')
    w('Cobblemon\'s licence files name no individual authors, so the credit goes to the Cobblemon team and '
      'contributors as a whole.\n\n')
    w('PixelPebbles is not affiliated with or endorsed by Cobblemon, Pixelmon, Nintendo, Game Freak or '
      'The Pokémon Company.\n\n')
    w('## Licences\n\n')
    w(f'- **{CC}**: {LICENSE_NAMES[CC]}, for the models, animations and textures. Cobblemon\'s '
      '`bedrock/pokemon/models` folder carries this licence, and many species folders repeat it. The licence file '
      'is copied next to each model; the full text is also in `licenses/CC-BY-NC-3.0.txt`.\n')
    w(f'- **{MPL}**: {LICENSE_NAMES[MPL]}, Cobblemon\'s repository licence, used only if a model has no licence file. '
      'Full text: `licenses/MPL-2.0.txt`.\n\n')
    w('These are converted (adapted) versions of the originals.\n\n')
    w('## Per species\n\n| Folder | Species | Licence |\n|---|---|---|\n')
    for folder, name, lic in rows:
        w(f'| {folder} | {name} | {lic} |\n')
    return buf.getvalue()


if __name__ == '__main__':
    main()
