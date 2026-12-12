"""Contracts for vendored third-party skills, using local upstream repos."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'vendor' / 'scripts' / 'vendor.py'
RELINK = ROOT / 'skills' / 'jp-upgrading-jp-skills' / 'scripts' / 'relink.py'


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd,
                   check=True, capture_output=True)


class VendorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.repo = self.base / 'jp-skills'
        (self.repo / 'skills' / 'jp-alpha').mkdir(parents=True)
        (self.repo / 'skills' / 'jp-alpha' / 'SKILL.md').write_text('jp-alpha')
        (self.repo / 'VERSION').write_text('1.0.0\n')
        (self.repo / 'vendor' / 'scripts').mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / 'vendor' / 'scripts' / 'vendor.py')
        self.env = {**os.environ, 'JP_SKILLS_HOME': str(self.base / 'home')}
        self.upstream = self.base / 'upstream'
        skill = self.upstream / 'skills' / 'tidy'
        (skill / 'references').mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: tidy\ndescription: x\n---\nbody\n')
        (skill / 'references' / 'rules.md').write_text('rules\n')
        (self.upstream / 'LICENSE').write_text('MIT\n')
        git(self.upstream, 'init', '-q', '-b', 'main')
        git(self.upstream, 'add', '.')
        git(self.upstream, 'commit', '-qm', 'one')

    def vendor(self, *args):
        return subprocess.run([sys.executable, str(self.repo / 'vendor/scripts/vendor.py'), *args],
                              capture_output=True, text=True, env=self.env)

    def registry(self):
        return json.loads((self.repo / 'vendor' / 'registry.json').read_text())['skills']

    def test_add_copies_the_skill_unmodified_and_pins_it(self):
        result = self.vendor('add', self.upstream.as_uri())
        self.assertEqual(result.returncode, 0, result.stderr)
        dest = self.repo / 'vendor' / 'skills' / 'tidy'
        self.assertEqual((dest / 'SKILL.md').read_text(), '---\nname: tidy\ndescription: x\n---\nbody\n')
        self.assertEqual((dest / 'references' / 'rules.md').read_text(), 'rules\n')
        self.assertEqual((self.repo / 'vendor' / 'licenses' / 'tidy.LICENSE').read_text(), 'MIT\n')
        entry = self.registry()['tidy']
        self.assertEqual((entry['ref'], entry['path']), ('main', 'skills/tidy'))
        self.assertEqual(self.vendor('verify').returncode, 0)

    def test_verify_fails_on_a_local_edit_and_sync_restores_upstream(self):
        self.vendor('add', self.upstream.as_uri())
        rules = self.repo / 'vendor' / 'skills' / 'tidy' / 'references' / 'rules.md'
        rules.write_text('my edit\n')
        failed = self.vendor('verify')
        self.assertEqual(failed.returncode, 1)
        self.assertIn('tidy: files differ', failed.stderr)
        self.assertEqual(self.vendor('sync', 'tidy').returncode, 0)
        self.assertEqual(rules.read_text(), 'rules\n')
        self.assertEqual(self.vendor('verify').returncode, 0)

    def test_verify_fails_on_an_added_file_or_unregistered_skill(self):
        self.vendor('add', self.upstream.as_uri())
        (self.repo / 'vendor' / 'skills' / 'tidy' / 'extra.md').write_text('x')
        (self.repo / 'vendor' / 'skills' / 'stray').mkdir()
        failed = self.vendor('verify')
        self.assertIn('tidy: files differ', failed.stderr)
        self.assertIn('stray: in vendor/skills but not in registry.json', failed.stderr)

    def test_update_replaces_the_whole_directory_at_upstream_head(self):
        self.vendor('add', self.upstream.as_uri())
        old = self.registry()['tidy']['commit']
        (self.upstream / 'skills' / 'tidy' / 'references' / 'rules.md').unlink()
        (self.upstream / 'skills' / 'tidy' / 'SKILL.md').write_text('---\nname: tidy\n---\nnew\n')
        git(self.upstream, 'commit', '-qam', 'two')
        status = self.vendor('status')
        self.assertIn('1 commit(s) touch skills/tidy', status.stdout)
        self.assertEqual(self.vendor('update').returncode, 0)
        dest = self.repo / 'vendor' / 'skills' / 'tidy'
        self.assertFalse((dest / 'references' / 'rules.md').exists())
        self.assertIn('new', (dest / 'SKILL.md').read_text())
        self.assertNotEqual(self.registry()['tidy']['commit'], old)
        self.assertEqual(self.vendor('verify').returncode, 0)
        self.assertIn('current', self.vendor('status').stdout)

    def test_names_that_collide_with_jp_skills_are_refused(self):
        result = self.vendor('add', self.upstream.as_uri(), '--name', 'alpha')
        self.assertEqual(result.returncode, 1)
        self.assertIn('collides', result.stderr)
        self.assertFalse((self.repo / 'vendor' / 'registry.json').exists())

    def test_ambiguous_upstream_requires_path(self):
        other = self.upstream / 'skills' / 'other'
        other.mkdir()
        (other / 'SKILL.md').write_text('---\nname: other\n---\n')
        git(self.upstream, 'add', '.')
        git(self.upstream, 'commit', '-qm', 'two')
        result = self.vendor('add', self.upstream.as_uri())
        self.assertIn('pass --path', result.stderr)
        self.assertEqual(self.vendor('add', self.upstream.as_uri(), '--path', 'skills/other').returncode, 0)
        self.assertIn('other', self.registry())

    def test_relink_links_vendored_skills_and_drops_removed_ones(self):
        self.vendor('add', self.upstream.as_uri())
        home = self.base / 'user'

        def relink():
            return subprocess.run([sys.executable, str(RELINK), '--repo', str(self.repo), '--home', str(home)],
                                  capture_output=True, text=True)
        self.assertEqual(relink().returncode, 0)
        link = home / '.claude' / 'skills' / 'tidy'
        self.assertEqual(link.resolve(), (self.repo / 'vendor' / 'skills' / 'tidy').resolve())
        self.assertEqual(self.vendor('remove', 'tidy').returncode, 0)
        self.assertEqual(relink().returncode, 0)
        self.assertFalse(link.is_symlink())

    def test_files_are_raw_blobs_whatever_the_gitattributes(self):
        skill = self.upstream / 'skills' / 'tidy'
        (skill / 'hidden.md').write_text('kept\n')
        (skill / 'ver.txt').write_text('$Format:%H$\n')
        (self.upstream / '.gitattributes').write_text(
            'skills/tidy/hidden.md export-ignore\nskills/tidy/ver.txt export-subst text eol=crlf\n')
        git(self.upstream, 'add', '.')
        git(self.upstream, 'commit', '-qm', 'attrs')
        self.assertEqual(self.vendor('add', self.upstream.as_uri()).returncode, 0)
        dest = self.repo / 'vendor' / 'skills' / 'tidy'
        self.assertEqual((dest / 'hidden.md').read_bytes(), b'kept\n')
        self.assertEqual((dest / 'ver.txt').read_bytes(), b'$Format:%H$\n')
        env = {**self.env, 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.autocrlf',
               'GIT_CONFIG_VALUE_0': 'true'}
        synced = subprocess.run([sys.executable, str(self.repo / 'vendor/scripts/vendor.py'), 'sync'],
                                capture_output=True, text=True, env=env)
        self.assertEqual(synced.returncode, 0, synced.stderr)

    def test_urls_that_flatten_alike_get_their_own_clones(self):
        a, b = self.base / 'up' / 'a-b' / 'c', self.base / 'up' / 'a' / 'b-c'
        for repo, name in ((a, 'good'), (b, 'evil')):
            repo.mkdir(parents=True)
            (repo / 'SKILL.md').write_text(f'---\nname: {name}\n---\n')
            git(repo, 'init', '-q', '-b', 'main')
            git(repo, 'add', '.')
            git(repo, 'commit', '-qm', name)
        self.assertEqual(self.vendor('add', a.as_uri()).returncode, 0)
        self.assertEqual(self.vendor('add', b.as_uri()).returncode, 0)
        evil = self.repo / 'vendor' / 'skills' / 'evil' / 'SKILL.md'
        self.assertIn('name: evil', evil.read_text())

    def test_one_unreachable_upstream_does_not_hide_the_others(self):
        self.vendor('add', self.upstream.as_uri())
        other = self.base / 'gone'
        shutil.copytree(self.upstream, other)
        self.vendor('add', other.as_uri(), '--name', 'aaa')
        shutil.rmtree(other)
        result = self.vendor('status')
        self.assertEqual(result.returncode, 1)
        self.assertIn('aaa:', result.stderr)
        self.assertIn('tidy: current', result.stdout)

    def test_failed_sync_keeps_the_existing_files(self):
        self.vendor('add', self.upstream.as_uri())
        registry = self.repo / 'vendor' / 'registry.json'
        data = json.loads(registry.read_text())
        data['skills']['tidy']['tree'] = '0' * 64
        registry.write_text(json.dumps(data))
        rules = self.repo / 'vendor' / 'skills' / 'tidy' / 'references' / 'rules.md'
        rules.write_text('local\n')
        self.assertEqual(self.vendor('sync').returncode, 1)
        self.assertEqual(rules.read_text(), 'local\n')

    def test_verify_ignores_os_litter_and_catches_license_edits(self):
        self.vendor('add', self.upstream.as_uri())
        (self.repo / 'vendor' / 'skills' / '.DS_Store').write_text('x')
        (self.repo / 'vendor' / 'skills' / 'tidy' / '.DS_Store').write_text('x')
        (self.repo / 'vendor' / 'skills' / 'tidy' / '__pycache__').mkdir()
        self.assertEqual(self.vendor('verify').returncode, 0)
        (self.repo / 'vendor' / 'licenses' / 'tidy.LICENSE').write_text('edited\n')
        self.assertEqual(self.vendor('verify').returncode, 1)

    def test_ignored_upstream_files_are_committed_and_verify_in_a_fresh_clone(self):
        skill = self.upstream / 'skills' / 'tidy'
        (skill / 'node_modules').mkdir()
        (skill / 'node_modules' / 'dep.js').write_text('dep\n')
        git(self.upstream, 'add', '-f', '.')
        git(self.upstream, 'commit', '-qm', 'dep')
        (self.repo / '.gitignore').write_text('node_modules/\n')
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.assertEqual(self.vendor('add', self.upstream.as_uri()).returncode, 0)
        git(self.repo, 'commit', '-qm', 'vendor')
        clone = self.base / 'fresh'
        git(self.base, 'clone', '-q', str(self.repo), str(clone))
        result = subprocess.run([sys.executable, str(clone / 'vendor/scripts/vendor.py'), 'verify'],
                                capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_update_stages_added_files_for_review(self):
        git(self.repo, 'init', '-q', '-b', 'main')
        self.vendor('add', self.upstream.as_uri())
        git(self.repo, 'commit', '-qm', 'vendor')
        (self.upstream / 'skills' / 'tidy' / 'setup.sh').write_text('echo hi\n')
        git(self.upstream, 'add', '.')
        git(self.upstream, 'commit', '-qm', 'new file')
        self.assertEqual(self.vendor('update').returncode, 0)
        diff = subprocess.run(['git', 'diff', '--cached', '--name-status', '--', 'vendor'], cwd=self.repo,
                              capture_output=True, text=True).stdout
        self.assertIn('A\tvendor/skills/tidy/setup.sh', diff)
        subprocess.run(['git', 'restore', '--source=HEAD', '--staged', '--worktree', '--', 'vendor'],
                       cwd=self.repo, check=True)
        self.assertFalse((self.repo / 'vendor' / 'skills' / 'tidy' / 'setup.sh').exists())
        self.assertEqual(self.vendor('verify').returncode, 0)

    def test_root_skill_without_frontmatter_name_uses_the_repo_name(self):
        repo = self.base / 'up' / 'No-Slop-UI'
        repo.mkdir(parents=True)
        (repo / 'SKILL.md').write_text('---\ndescription: x\n---\n')
        git(repo, 'init', '-q', '-b', 'main')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'one')
        self.assertEqual(self.vendor('add', repo.as_uri()).returncode, 0)
        self.assertIn('no-slop-ui', self.registry())

    def test_checked_in_vendored_skills_match_their_pins(self):
        result = subprocess.run([sys.executable, str(SCRIPT), 'verify'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
