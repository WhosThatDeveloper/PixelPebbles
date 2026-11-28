"""batch.py: convert every distinct Cobblemon Pokemon model (all resolvers, all variations) and summarise failures.

Usage: uv run --with numpy python -I tools/batch.py [--cobblemon ./cobblemon] [--out ./out/batch] [--jobs 8]
                                                   [--only 0001_bulbasaur,0025_pikachu]
Writes <out>/<folder>/<model>.glb + <out>/summary.json
"""
import argparse, collections, glob, json, os, sys, traceback
from multiprocessing import Pool

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import convert  # noqa: E402
import kposer  # noqa: E402

BR = f'./cobblemon/{convert.ASSETS_SUBDIR}/bedrock/pokemon'
OUT = './out/batch'


def configure(cobblemon, out):
    """Set the Cobblemon clone and output folder (also run in every worker: spawned workers re-import this module)."""
    global BR, OUT, _groups
    BR, OUT, _groups = f'{cobblemon}/{convert.ASSETS_SUBDIR}/bedrock/pokemon', out, None
    kposer.set_root(cobblemon)


def jobs_for(folder):
    """(model id, poser id, resolver file, aspects) for every variation that names a model."""
    out, seen, poser = [], set(), None  # later resolvers (order 1, 2..) inherit the base resolver's poser
    rvs = [(json.load(open(rf, encoding='utf-8')), rf) for rf in glob.glob(f'{BR}/resolvers/{folder}/*.json')]
    for rv, rf in sorted(rvs, key=lambda x: (x[0].get('order', 0), x[1])):
        for v in rv.get('variations', []):
            poser = v.get('poser', poser)
            if 'model' in v and (v['model'], poser) not in seen:
                seen.add((v['model'], poser))
                out.append((v['model'], poser, os.path.basename(rf), v.get('aspects', [])))
    return out


def convert_one(folder, model, poser, out_path, clip_override=None):
    """Find the geo, poser and animations of one (model, poser) of a folder and convert it -> (report, [poser path])."""
    mname = model.split(':', 1)[1].replace('.geo', '')
    geo = glob.glob(f'{BR}/models/**/{mname}.geo.json', recursive=True)
    if not geo:
        raise FileNotFoundError(f'no geo for {model}')
    pz = glob.glob(f'{BR}/posers/**/{poser.split(":", 1)[1]}.json', recursive=True) if poser else []
    if not pz and poser:
        k = kposer.find(poser)
        pz = [k] if k else []
    if not pz:
        raise FileNotFoundError(f'no poser for {poser}')
    group_dir = os.path.dirname(pz[0]) if pz[0].endswith('.json') else f'{BR}/posers/{folder}'
    anims = glob.glob(f'{BR}/animations/{folder}/*.animation.json') or \
        glob.glob(f'{BR}/animations/**/{os.path.basename(group_dir)}/*.animation.json', recursive=True)
    # posers can reference animation groups from other folders (shared or special); load all that match
    return convert.build(geo[0], anims or all_anims_for(pz[0]), pz[0], out_path, clip_override), pz


def stem_for(model, poser, jobs):
    """File stem of a (model, poser): the model's name, plus the poser's when the same model has several posers."""
    mname = model.split(':', 1)[1].replace('.geo', '')
    if sum(1 for j in jobs if j[0] == model) > 1 and poser:
        return f"{mname}@{poser.split(':', 1)[1]}"
    return mname


def run(folder):
    results = []
    jobs = jobs_for(folder)
    for model, poser, rf, aspects in jobs:
        convert._cache.clear()
        convert.molang_failures.clear()
        r = {'folder': folder, 'model': model, 'poser': poser, 'resolver': rf, 'aspects': aspects}
        try:
            stem = stem_for(model, poser, jobs)
            os.makedirs(f'{OUT}/{folder}', exist_ok=True)
            rep, pz = convert_one(folder, model, poser, f'{OUT}/{folder}/{stem}.glb')
            r['glb'] = f'{folder}/{stem}.glb'
            if 'battle_idle' in rep['clip_src']:  # a second, small model for battles: its idle is the battle stance
                convert_one(folder, model, poser, f'{OUT}/{folder}/{stem}.battle.glb',
                            {'idle': rep['clip_src']['battle_idle']})
                r['battle_glb'] = f'{folder}/{stem}.battle.glb'
            r.update(ok=True, joints=rep['joints'], bones=rep['bones'], vertices=rep['vertices'],
                     clips={k: (v if isinstance(v, str) else v['length_s']) for k, v in rep['clips'].items()},
                     look=rep['look_bone'], molang_failures=len(convert.molang_failures),
                     molang_examples=list(convert.molang_failures.items())[:2], kotlin=pz[0].endswith('.kt'))
        except SystemExit as e:
            r.update(ok=False, error=str(e))
        except Exception as e:
            r.update(ok=False, error=f'{type(e).__name__}: {e}', trace=traceback.format_exc()[-600:])
        results.append(r)
    return results


_groups = None


def all_anims_for(poser_path):
    """Animation files whose group is referenced by the poser (q.bedrock('<group>', ...))."""
    import re
    global _groups
    if _groups is None:
        _groups = collections.defaultdict(list)
        for f in glob.glob(f'{BR}/animations/**/*.animation.json', recursive=True):
            _groups[os.path.basename(f).split('.')[0]].append(f)
    txt = open(poser_path, encoding='utf-8').read()
    names = set(re.findall(r"""(?:q\.bedrock(?:_primary|_stateful|_quirk)?|bedrock(?:Stateful)?)\(\s*['"]([^'"]+)['"]""", txt))
    return [f for n in names for f in _groups.get(n, [])]


def main():
    ap = argparse.ArgumentParser(description='Convert every Cobblemon model and write a summary.')
    ap.add_argument('--cobblemon', default='./cobblemon', help='Cobblemon clone (default ./cobblemon)')
    ap.add_argument('--out', default='./out/batch', help='output folder (default ./out/batch)')
    ap.add_argument('--jobs', type=int, default=8, help='worker processes (default 8)')
    ap.add_argument('--only', help='comma-separated dex folders, e.g. 0001_bulbasaur,0025_pikachu')
    a = ap.parse_args()
    configure(a.cobblemon, a.out)
    if not os.path.isdir(BR):
        raise SystemExit(f'no Cobblemon models in {BR}: run tools/fetch_cobblemon.py first, or pass --cobblemon')
    folders = sorted(os.path.basename(p) for p in glob.glob(f'{BR}/resolvers/*') if os.path.isdir(p))
    if a.only:
        folders = a.only.split(',')
    os.makedirs(OUT, exist_ok=True)
    with Pool(a.jobs, initializer=configure, initargs=(a.cobblemon, a.out)) as pool:
        res = [r for rs in pool.imap_unordered(run, folders) for r in rs]
    ok = [r for r in res if r.get('ok')]
    bad = [r for r in res if not r.get('ok')]
    errs = collections.Counter(r['error'].split(':')[0] + ': ' + r['error'].split(':', 1)[-1][:60] for r in bad)
    clipc = collections.Counter(c for r in ok for c, v in r['clips'].items() if not str(v).startswith('missing'))
    summary = {
        'folders': len(folders), 'models': len(res), 'converted': len(ok), 'failed': len(bad),
        'errors': errs.most_common(), 'clips_present': dict(clipc),
        'no_idle': [r['model'] for r in ok if 'idle' not in r['clips'] or str(r['clips']['idle']).startswith('missing')],
        'no_walk': len([r for r in ok if 'walk' not in r['clips']]),
        'no_look_bone': len([r for r in ok if not r['look']]),
        'over_200_joints': [r['model'] for r in bad if 'animated bones' in r.get('error', '')],
        'molang_failures_models': len([r for r in ok if r['molang_failures']]),
        'molang_examples': [e for r in ok for e in r['molang_examples']][:12],
        'max_joints': max((r['joints'] for r in ok), default=0),
    }
    json.dump({'summary': summary, 'results': sorted(res, key=lambda r: (r['folder'], r['model']))},
              open(f'{OUT}/summary.json', 'w'), indent=1)
    print(json.dumps(summary, indent=1)[:6000])


if __name__ == '__main__':
    main()
