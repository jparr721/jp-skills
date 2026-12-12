#!/usr/bin/env python3
"""Vendor third-party skills into jp-skills, byte for byte.

Each vendored skill is an unmodified copy of one directory of an upstream git
repository at a pinned commit. Files are read as raw git blobs, so upstream
.gitattributes and local git configuration never change them. registry.json
records the source, the commit and a content hash, so `verify` fails if anyone
edits a vendored file. Upstream changes arrive only through `update`, which
replaces the whole directory; nothing is merged and nothing links to the
upstream clone. Reference clones live under <jp-skills home>/cache/vendor/.

Commands:
  add URL      vendor a skill (finds SKILL.md, or use --path) and pin upstream HEAD
  status       show each skill's pin and how far upstream moved
  update       move pins to upstream HEAD and replace the files (all, or NAMES)
  sync         rewrite the files at the pinned commit (repairs local edits)
  verify       fail when a vendored directory differs from its pinned hash
  remove NAME  delete a vendored skill and its registry entry

add, update, sync and remove stage their changes in git (ignored files too), so
`git diff --cached -- vendor` shows every added, changed and deleted file.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

VENDOR = Path(__file__).resolve().parents[1]
REPO = VENDOR.parent
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')
# Operating-system and interpreter litter: never vendored, never hashed.
JUNK_NAMES = {'.DS_Store', 'Thumbs.db', 'desktop.ini', '__pycache__'}
JUNK_SUFFIXES = ('.pyc', '.pyo')
FILE_MODES = {'100644': 0o644, '100755': 0o755}
LICENSE_RE = re.compile(r'(LICEN[CS]E|COPYING)(\.|$)', re.I)


class VendorError(Exception):
    pass


def home() -> Path:
    if os.environ.get('JP_SKILLS_HOME'):
        return Path(os.environ['JP_SKILLS_HOME'])
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'jp-skills'


def skills_dir() -> Path:
    return VENDOR / 'skills'


def license_path(name: str) -> Path:
    return VENDOR / 'licenses' / f'{name}.LICENSE'


def registry_path() -> Path:
    return VENDOR / 'registry.json'


def load() -> dict:
    path = registry_path()
    return json.loads(path.read_text()) if path.is_file() else {'skills': {}}


def save(reg: dict) -> None:
    reg['skills'] = dict(sorted(reg['skills'].items()))
    registry_path().write_text(json.dumps(reg, indent=2) + '\n')


def git(*args, binary=False) -> str | bytes:
    proc = subprocess.run(['git', *args], capture_output=True)
    if proc.returncode:
        raise VendorError(f'git {" ".join(args)} failed: {proc.stderr.decode(errors="replace").strip()}')
    return proc.stdout if binary else proc.stdout.decode().strip()


def is_junk(rel: PurePosixPath) -> bool:
    return any(part in JUNK_NAMES for part in rel.parts) or rel.name.endswith(JUNK_SUFFIXES)


def clone_for(url: str) -> Path:
    slug = re.sub(r'[^A-Za-z0-9._-]+', '-', re.sub(r'^[a-z+]+://', '', url).removesuffix('.git')).strip('-')
    return home() / 'cache' / 'vendor' / f'{slug[-60:]}-{hashlib.sha256(url.encode()).hexdigest()[:12]}'


def fetch(url: str) -> Path:
    clone = clone_for(url)
    if (clone / 'HEAD').is_file():
        if git('-C', str(clone), 'config', 'remote.origin.url') != url:
            raise VendorError(f'cache clone {clone} does not track {url}; delete it and retry')
    else:
        clone.parent.mkdir(parents=True, exist_ok=True)
        git('clone', '--quiet', '--bare', url, str(clone))
        # A bare clone maps branches to refs/heads; add origin/* so refs resolve the same way.
        git('-C', str(clone), 'config', 'remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*')
    git('-C', str(clone), 'fetch', '--quiet', '--prune', 'origin')
    git('-C', str(clone), 'remote', 'set-head', 'origin', '--auto')
    return clone


def default_branch(clone: Path) -> str:
    return git('-C', str(clone), 'rev-parse', '--abbrev-ref', 'origin/HEAD').removeprefix('origin/')


def head_of(clone: Path, ref: str) -> str:
    return git('-C', str(clone), 'rev-parse', f'origin/{ref}^{{commit}}')


def find_skill_path(clone: Path, commit: str, name: str | None) -> str:
    files = git('-C', str(clone), 'ls-tree', '-r', '--name-only', commit).splitlines()
    if 'SKILL.md' in files:
        return '.'
    candidates = sorted(str(PurePosixPath(f).parent) for f in files if PurePosixPath(f).name == 'SKILL.md')
    if name:
        named = [c for c in candidates if PurePosixPath(c).name == name]
        if len(named) == 1:
            return named[0]
    if len(candidates) == 1:
        return candidates[0]
    raise VendorError('cannot pick a skill directory; pass --path. SKILL.md found in: '
                      + (', '.join(candidates) or 'none'))


def skill_name(skill_md: bytes) -> str | None:
    match = re.match(rb'---\s*\n(.*?)\n---', skill_md, re.S)
    if match:
        line = re.search(rb'^name:\s*["\']?([^"\'\n]+?)["\']?\s*$', match.group(1), re.M)
        if line:
            return line.group(1).decode()
    return None


def blobs(clone: Path, commit: str, path: str):
    """Yield (relative path, file mode, blob id) for every file under commit:path."""
    treeish = commit if path == '.' else f'{commit}:{path}'
    for record in git('-C', str(clone), 'ls-tree', '-r', '-z', treeish, binary=True).split(b'\0'):
        if not record:
            continue
        meta, raw = record.split(b'\t', 1)
        mode, kind, blob = meta.decode().split()
        rel = PurePosixPath(raw.decode())
        if rel.is_absolute() or '..' in rel.parts:
            raise VendorError(f'unsafe path upstream: {rel}')
        if kind != 'blob' or mode not in FILE_MODES:
            raise VendorError(f'upstream entry is not a regular file: {rel} (mode {mode})')
        yield rel, FILE_MODES[mode], blob


def extract(clone: Path, commit: str, path: str, dest: Path) -> list[str]:
    """Write the raw blobs at commit:path into dest. Returns the junk paths it left out."""
    skipped = []
    dest.mkdir(parents=True)
    for rel, mode, blob in blobs(clone, commit, path):
        if is_junk(rel):
            skipped.append(str(rel))
            continue
        target = dest.joinpath(*rel.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git('-C', str(clone), 'cat-file', 'blob', blob, binary=True))
        target.chmod(mode)
    if not (dest / 'SKILL.md').is_file():
        raise VendorError(f'no SKILL.md at {path} in {commit[:12]}')
    return skipped


def tree_hash(root: Path, license_file: Path | None = None) -> str:
    """sha256 over every file's relative path, executable bit and content, plus the kept license."""
    digest = hashlib.sha256()
    files = [p for p in root.rglob('*') if not is_junk(PurePosixPath(p.relative_to(root).as_posix()))]
    for file in sorted(f for f in files if f.is_symlink() or not f.is_dir()):
        rel = file.relative_to(root).as_posix()
        if file.is_symlink() or not file.is_file():
            raise VendorError(f'vendored entry is not a regular file: {file}')
        mode = 'x' if os.access(file, os.X_OK) else '-'
        digest.update(f'{rel}\0{mode}\0{hashlib.sha256(file.read_bytes()).hexdigest()}\n'.encode())
    if license_file is not None and license_file.is_file():
        digest.update(b'\0license\0' + hashlib.sha256(license_file.read_bytes()).digest())
    return digest.hexdigest()


def upstream_license(clone: Path, entry: dict) -> bytes | None:
    """The repo's root license, kept only when the skill directory is not the repo root."""
    if entry['path'] == '.':
        return None
    root = git('-C', str(clone), 'ls-tree', '--name-only', entry['commit']).splitlines()
    found = sorted(f for f in root if LICENSE_RE.match(f))
    return git('-C', str(clone), 'show', f'{entry["commit"]}:{found[0]}', binary=True) if found else None


def reserved_names() -> set[str]:
    names = set()
    for base in (REPO / 'skills', REPO / 'jpstack' / 'skills'):
        if base.is_dir():
            names |= {p.name for p in base.iterdir() if p.is_dir()}
    return names | {n[3:] for n in names if n.startswith('jp-')}


def in_git_checkout() -> bool:
    return subprocess.run(['git', '-C', str(REPO), 'rev-parse', '--show-toplevel'],
                          capture_output=True, text=True).stdout.strip() == str(REPO.resolve())


def stage(name: str) -> None:
    """Stage the skill, its license and the registry, ignored files included, so a review sees all of it."""
    if not in_git_checkout():
        return
    paths = [str(p) for p in (skills_dir() / name, license_path(name), registry_path())]
    tracked = git('-C', str(REPO), 'ls-files', '--', *paths).splitlines()
    present = [p for p in paths if Path(p).exists() or any((REPO / t) == Path(p) or
                                                           str(REPO / t).startswith(p + os.sep) for t in tracked)]
    if present:
        git('-C', str(REPO), 'add', '--force', '--all', '--', *present)


def install(name: str, entry: dict, clone: Path, expect: str | None = None) -> None:
    """Replace vendor/skills/<name> with the pinned upstream tree. With expect, keep the old files on mismatch."""
    skills_dir().mkdir(parents=True, exist_ok=True)
    staging = skills_dir() / f'.{name}.staging'
    shutil.rmtree(staging, ignore_errors=True)
    try:
        skipped = extract(clone, entry['commit'], entry['path'], staging)
        license_bytes = upstream_license(clone, entry)
        staged_license = staging.parent / f'.{name}.license'
        if license_bytes is not None:
            staged_license.write_bytes(license_bytes)
        digest = tree_hash(staging, staged_license if license_bytes is not None else None)
        if expect is not None and digest != expect:
            raise VendorError(f'{name}: upstream {entry["commit"][:12]} does not match the pinned hash')
        final = skills_dir() / name
        if final.exists():
            shutil.rmtree(final)
        staging.rename(final)
        dest = license_path(name)
        if license_bytes is None:
            dest.unlink(missing_ok=True)
        else:
            dest.parent.mkdir(exist_ok=True)
            staged_license.replace(dest)
        entry['tree'] = digest
        for path in skipped:
            print(f'{name}: left out junk file {path}')
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        (skills_dir() / f'.{name}.license').unlink(missing_ok=True)


def stamp() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def default_name(url: str) -> str:
    return url.rstrip('/').removesuffix('.git').rsplit('/', 1)[-1].rsplit(':', 1)[-1].lower()


def cmd_add(args) -> int:
    reg = load()
    clone = fetch(args.url)
    ref = args.ref or default_branch(clone)
    commit = head_of(clone, ref)
    path = args.path or find_skill_path(clone, commit, args.name)
    skill_md = 'SKILL.md' if path == '.' else f'{path}/SKILL.md'
    name = args.name or skill_name(git('-C', str(clone), 'show', f'{commit}:{skill_md}', binary=True)) \
        or (PurePosixPath(path).name if path != '.' else default_name(args.url))
    if not NAME_RE.match(name) or name.startswith('jp-'):
        raise VendorError(f'invalid vendored skill name: {name!r} (lowercase, and no jp- prefix)')
    if name in reserved_names():
        raise VendorError(f'{name} collides with a jp-skills or jpstack skill')
    if name in reg['skills'] and reg['skills'][name]['repo'] != args.url:
        raise VendorError(f'{name} is already vendored from {reg["skills"][name]["repo"]}')
    entry = {'repo': args.url, 'ref': ref, 'path': path, 'commit': commit}
    install(name, entry, clone)
    entry['synced_at'] = stamp()
    reg['skills'][name] = entry
    save(reg)
    stage(name)
    print(f'vendored {name} from {args.url} ({path}) at {commit[:12]}')
    return 0


def selected(reg: dict, names: list[str]) -> dict:
    missing = [n for n in names if n not in reg['skills']]
    if missing:
        raise VendorError(f'not vendored: {", ".join(missing)}')
    return {n: e for n, e in reg['skills'].items() if not names or n in names}


def each(names: list[str], work) -> int:
    """Run work(reg, name, entry) per skill. One failure is reported and does not stop the others."""
    reg = load()
    failed = 0
    for name, entry in selected(reg, names).items():
        try:
            work(reg, name, entry)
        except VendorError as exc:
            failed += 1
            print(f'vendor: {name}: {exc}', file=sys.stderr)
    return 1 if failed else 0


def status_one(reg, name, entry) -> None:
    clone = fetch(entry['repo'])
    head = head_of(clone, entry['ref'])
    if head == entry['commit']:
        print(f'{name}: current at {head[:12]}')
        return
    spec = entry['path']
    log = git('-C', str(clone), 'log', '--oneline', f'{entry["commit"]}..{head}', '--', spec).splitlines()
    print(f'{name}: {entry["commit"][:12]} -> {head[:12]}, {len(log)} commit(s) touch {spec}')
    for line in log:
        print(f'  {line}')


def update_one(reg, name, entry) -> None:
    clone = fetch(entry['repo'])
    head = head_of(clone, entry['ref'])
    if head == entry['commit']:
        print(f'{name}: already at {head[:12]}')
        return
    candidate = {**entry, 'commit': head}
    install(name, candidate, clone)
    entry.update(candidate, synced_at=stamp())
    save(reg)
    stage(name)
    print(f'{name}: updated to {head[:12]}. Review every staged file: git diff --cached -- vendor')


def sync_one(reg, name, entry) -> None:
    install(name, entry, fetch(entry['repo']), expect=entry['tree'])
    stage(name)
    print(f'{name}: restored at {entry["commit"][:12]}')


def cmd_verify(args) -> int:
    reg = load()
    problems = []
    present = {p.name for p in skills_dir().iterdir() if not p.name.startswith('.')} \
        if skills_dir().is_dir() else set()
    for extra in sorted(present - set(reg['skills'])):
        problems.append(f'{extra}: in vendor/skills but not in registry.json')
    reserved = reserved_names()
    for name, entry in selected(reg, args.names).items():
        root = skills_dir() / name
        if name in reserved:
            problems.append(f'{name}: collides with a jp-skills or jpstack skill')
        if not (root / 'SKILL.md').is_file():
            problems.append(f'{name}: missing vendor/skills/{name}/SKILL.md')
            continue
        lic = license_path(name)
        try:
            digest = tree_hash(root, lic if lic.is_file() else None)
        except VendorError as exc:
            problems.append(f'{name}: {exc}')
            continue
        if digest != entry['tree']:
            problems.append(f'{name}: files differ from upstream {entry["commit"][:12]}; '
                            f'run `vendor.py sync {name}` or `update {name}`')
    if problems:
        raise VendorError('\n'.join(problems))
    print(f'verified {len(reg["skills"])} vendored skill(s)')
    return 0


def cmd_remove(args) -> int:
    reg = load()
    selected(reg, [args.name])
    shutil.rmtree(skills_dir() / args.name, ignore_errors=True)
    license_path(args.name).unlink(missing_ok=True)
    del reg['skills'][args.name]
    save(reg)
    stage(args.name)
    print(f'removed {args.name}; run relink.py to drop its registry links')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('url')
    add.add_argument('--path', help='skill directory inside the upstream repo (default: find SKILL.md)')
    add.add_argument('--name', help='skill name (default: SKILL.md frontmatter name)')
    add.add_argument('--ref', help='branch to track (default: upstream default branch)')
    add.set_defaults(func=cmd_add)
    for command, work in (('status', status_one), ('update', update_one), ('sync', sync_one)):
        p = sub.add_parser(command)
        p.add_argument('names', nargs='*')
        p.set_defaults(func=lambda a, work=work: each(a.names, work))
    verify = sub.add_parser('verify')
    verify.add_argument('names', nargs='*')
    verify.set_defaults(func=cmd_verify)
    remove = sub.add_parser('remove')
    remove.add_argument('name')
    remove.set_defaults(func=cmd_remove)
    args = parser.parse_args()
    try:
        return args.func(args)
    except VendorError as exc:
        print(f'vendor: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
