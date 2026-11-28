"""fetch_cobblemon.py: make a sparse, blob-filtered clone of Cobblemon with only what the converter reads.

Usage: python tools/fetch_cobblemon.py [--dest ./cobblemon] [--url https://gitlab.com/cable-mc/cobblemon.git]
                                       [--branch main] [--full-history]

Run it again to update an existing clone.

The sparse paths are handed to git on stdin, never on a command line, so Git Bash's (MSYS) path conversion cannot
turn `/LICENSE` into a path inside the Git install folder. If you ever run the equivalent git commands by hand in
Git Bash, prefix them with MSYS_NO_PATHCONV=1.
"""
import argparse, os, subprocess, sys

URL = 'https://gitlab.com/cable-mc/cobblemon.git'
SPARSE = [
    '/LICENSE',
    '/README.md',
    '/common/src/main/resources/assets/cobblemon/bedrock/pokemon/',
    '/common/src/main/resources/assets/cobblemon/textures/pokemon/',
    '/common/src/main/resources/data/cobblemon/species/',
    '/common/src/main/kotlin/com/cobblemon/mod/common/client/render/models/blockbench/pokemon/',
]


def git(*args, cwd=None, stdin=None):
    cmd = ['git', '-c', 'core.longpaths=true', *args]
    print('+', ' '.join(cmd), flush=True)
    env = dict(os.environ, MSYS_NO_PATHCONV='1', MSYS2_ARG_CONV_EXCL='*')
    r = subprocess.run(cmd, cwd=cwd, input=stdin, text=True, env=env)
    if r.returncode:
        raise SystemExit(f'git failed ({r.returncode}): {" ".join(args[:2])}')


def main():
    ap = argparse.ArgumentParser(description='Sparse, blob-filtered clone of the Cobblemon repository.')
    ap.add_argument('--dest', default='./cobblemon', help='where to clone (default ./cobblemon)')
    ap.add_argument('--url', default=URL, help=f'repository URL (default {URL})')
    ap.add_argument('--branch', default='main', help='branch to check out (default main)')
    ap.add_argument('--full-history', action='store_true', help='fetch all commits (default: only the latest)')
    a = ap.parse_args()
    paths = '\n'.join(SPARSE) + '\n'
    if os.path.isdir(os.path.join(a.dest, '.git')):
        git('sparse-checkout', 'set', '--no-cone', '--stdin', cwd=a.dest, stdin=paths)
        git('pull', '--ff-only', 'origin', a.branch, cwd=a.dest)
    else:
        if os.path.exists(a.dest) and os.listdir(a.dest):
            raise SystemExit(f'{a.dest} exists and is not a git clone; remove it or pass --dest')
        depth = [] if a.full_history else ['--depth', '1']
        git('clone', '--filter=blob:none', '--no-checkout', '--single-branch', '--branch', a.branch, *depth,
            '--config', 'core.longpaths=true', a.url, a.dest)
        git('sparse-checkout', 'set', '--no-cone', '--stdin', cwd=a.dest, stdin=paths)
        git('checkout', a.branch, cwd=a.dest)
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=a.dest, capture_output=True, text=True).stdout.strip()
    print(f'Cobblemon {a.branch} at {head or "?"} in {a.dest}')


if __name__ == '__main__':
    sys.exit(main())
