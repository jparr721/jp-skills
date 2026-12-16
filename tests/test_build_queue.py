"""Behavior checks for the jp-build-queue scripts, run in a scratch home with real processes."""
from pathlib import Path
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'skills/jp-build-queue/scripts/host_build.py'
sys.path.insert(0, str(SCRIPT.parent))
import guard  # noqa: E402


class QueueCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.log = self.home / 'log'
        self.log.touch()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(('GIT_', 'HOST_BUILD', 'CLAUDE_CONFIG', 'CODEX_HOME', 'XDG_'))}
        self.env.update(HOME=str(self.home), JP_SKILLS_HOME=str(self.home / 'jp'))
        self.procs = []
        self.addCleanup(self.stop_all)
        self.a, self.b = self.folder('a'), self.folder('b')

    def folder(self, name):
        path = self.home / name
        path.mkdir()
        return path

    def stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
            p.wait()

    def run_tool(self, *args, cwd=None, **kw):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.home, env=self.env,
                              capture_output=True, text=True, timeout=30, **kw)

    def start(self, name, cwd, gate=True):
        """A build that logs its start, waits for a gate file, then logs its end."""
        body = f'echo +{name} >> "{self.log}"; '
        if gate:
            body += f'while [ ! -e "{self.home}/go-{name}" ]; do sleep 0.05; done; '
        body += f'echo -{name} >> "{self.log}"'
        p = subprocess.Popen([sys.executable, str(SCRIPT), 'sh', '-c', body], cwd=cwd, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def open_gate(self, name):
        (self.home / f'go-{name}').touch()

    def events(self):
        return self.log.read_text().split()

    def until(self, check, message):
        deadline = time.time() + 15
        while time.time() < deadline:
            if check():
                return
            time.sleep(0.05)
        self.fail(f'{message}; log {self.events()}; {self.run_tool("--status").stdout}')

    def started(self, name):
        self.until(lambda: f'+{name}' in self.events(), f'{name} did not start')

    def waiting(self, count):
        self.until(lambda: self.run_tool('--status').stdout.count('waiting') == count, f'not {count} waiting')


class ModeTests(QueueCase):
    def test_project_mode_runs_projects_together_and_one_build_per_project(self):
        self.start('a1', self.a)
        self.started('a1')
        self.start('a2', self.a)
        self.waiting(1)
        self.start('b1', self.b)
        self.started('b1')
        self.assertNotIn('+a2', self.events())
        self.open_gate('a1')
        self.started('a2')
        self.assertLess(self.events().index('-a1'), self.events().index('+a2'))

    def test_global_mode_runs_one_build_in_arrival_order(self):
        self.run_tool('--mode', 'global')
        self.start('a1', self.a)
        self.started('a1')
        self.start('b1', self.b)
        self.waiting(1)
        self.start('a2', self.a)
        self.waiting(2)
        for name in ('a1', 'b1', 'a2'):
            self.open_gate(name)
        self.until(lambda: len(self.events()) == 6, 'builds did not finish')
        self.assertEqual(self.events(), ['+a1', '-a1', '+b1', '-b1', '+a2', '-a2'])

    def test_switch_to_project_releases_a_waiting_build(self):
        self.run_tool('--mode', 'global')
        self.start('a1', self.a)
        self.started('a1')
        self.start('b1', self.b)
        self.waiting(1)
        self.run_tool('--mode', 'project')
        self.started('b1')

    def test_switch_to_global_lets_running_builds_finish_first(self):
        self.start('a1', self.a)
        self.started('a1')
        self.start('a2', self.a)
        self.waiting(1)
        self.start('b1', self.b)
        self.started('b1')
        self.run_tool('--mode', 'global')
        self.open_gate('a1')
        self.until(lambda: '-a1' in self.events(), 'a1 did not end')
        time.sleep(2.5)
        self.assertNotIn('+a2', self.events())
        self.open_gate('b1')
        self.started('a2')


class ProjectTests(QueueCase):
    def git(self, *args, cwd):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'protocol.file.allow=always', *args],
                       cwd=cwd, env=self.env, check=True, capture_output=True)

    def project(self, cwd):
        return self.run_tool('--project', cwd=cwd).stdout.strip()

    def test_worktree_subfolder_and_submodule_map_to_the_parent_project(self):
        for repo in (self.a, self.b):
            self.git('init', cwd=repo)
            (repo / 'sub').mkdir()
            (repo / 'sub/f').touch()
            self.git('add', '.', cwd=repo)
            self.git('commit', '-m', 'x', cwd=repo)
        self.git('worktree', 'add', str(self.home / 'elsewhere'), cwd=self.a)
        self.git('submodule', 'add', str(self.b), 'mod', cwd=self.a)
        self.git('worktree', 'add', str(self.home / 'modtree'), cwd=self.a / 'mod')
        parent = self.project(self.a)
        self.assertEqual(self.project(self.home / 'modtree'), parent)
        self.assertEqual(parent, str(self.a))
        self.assertEqual(self.project(self.home / 'elsewhere'), parent)
        self.assertEqual(self.project(self.a / 'sub'), parent)
        self.assertEqual(self.project(self.a / 'mod'), parent)
        self.assertEqual(self.project(self.b), str(self.b))

    def test_folder_outside_git_is_its_own_project(self):
        self.assertEqual(self.project(self.a), str(self.a))


class RobustnessTests(QueueCase):
    def test_exit_code_and_nested_call(self):
        nested = self.run_tool(sys.executable, str(SCRIPT), 'sh', '-c', 'exit 7')
        self.assertEqual(nested.returncode, 7)

    def test_missing_command_frees_the_slot(self):
        self.assertEqual(self.run_tool('no-such-command-xyz').returncode, 127)
        self.assertIn('idle', self.run_tool('--status').stdout)

    def test_stale_ticket_variable_does_not_skip_the_queue(self):
        self.start('a1', self.a)
        self.started('a1')
        self.env['HOST_BUILD_TICKET'] = '99999999'
        self.start('a2', self.a)
        self.waiting(1)

    def test_killed_wrapper_holds_the_slot_until_its_build_ends(self):
        first = self.start('a1', self.a)
        self.started('a1')
        first.kill()
        first.wait()
        self.start('a2', self.a)
        self.waiting(1)
        self.open_gate('a1')
        self.started('a2')

    def test_stopped_waiter_leaves_the_queue(self):
        self.start('a1', self.a)
        self.started('a1')
        waiter = self.start('a2', self.a)
        self.waiting(1)
        waiter.send_signal(signal.SIGTERM)
        waiter.wait(timeout=10)
        self.waiting(0)


    def build_with_compiler(self, *wrapper):
        """A build whose shell waits for a compiler process that has a unique name."""
        tag = f'{time.time() % 1000 + 1000:.3f}'
        p = subprocess.Popen([*wrapper, sys.executable, str(SCRIPT), 'sh', '-c', f'sleep {tag}; true'], cwd=self.a,
                             env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        alive = lambda: subprocess.run(['pgrep', '-f', f'^sleep {tag}'], capture_output=True).returncode == 0
        self.until(alive, 'compiler did not start')
        return p, alive

    def test_stopped_build_takes_its_compilers_with_it(self):
        p, alive = self.build_with_compiler()
        p.terminate()
        p.wait(timeout=15)
        self.assertFalse(alive())

    def test_nohup_build_survives_a_hangup(self):
        p, alive = self.build_with_compiler('nohup')
        p.send_signal(signal.SIGHUP)
        time.sleep(0.5)
        self.assertTrue(alive())

    def test_build_runs_without_ps(self):
        tools = self.folder('tools')
        for name in ('nice', 'git', 'sh', 'true'):
            (tools / name).symlink_to(subprocess.run(['which', name], capture_output=True, text=True).stdout.strip())
        self.env['PATH'] = str(tools)
        self.assertEqual(self.run_tool('true').returncode, 0)

    def test_damaged_counter_does_not_stop_builds(self):
        self.run_tool('true')
        (self.home / 'jp/build-queue/counter').write_text('')
        self.assertEqual(self.run_tool('true').returncode, 0)

    def test_leading_assignment(self):
        self.assertEqual(self.run_tool('CODE=5', 'sh', '-c', 'exit $CODE').returncode, 5)


class GuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)

    def heavy(self, command, also=()):
        return guard.heavy_command(command, str(self.cwd), also)

    def test_direct_builds_are_found(self):
        for command in ('xcodebuild -scheme A build', 'cd x && swift test', 'FOO=1 time cargo build --release',
                        'just test -only-testing:X', 'make', 'nohup ./gradlew assemble &', 'xcrun xcodebuild test',
                        'bash -c "swift build"', 'cargo +nightly test', 'make -j8', 'make -C sub 2>&1 | tail', 'make all > log', 'cd x # go\nswift build',
                        "ls # don't\nswift build", 'go -C sub test ./...', 'cargo --manifest-path a/Cargo.toml build',
                        'xcodebuild -showBuildTimingSummary build', 'out="$(swift build 2>&1)"', 'x=`swift build`',
                        'docker compose up --build', 'docker buildx build .', 'go test -v ./...', 'swift test &> log',
                        './gradlew clean assemble', 'cmake --build out', 'diff <(swift build) x', 'echo hi; (cd a; go test ./...)',
                        'env -u X xcodebuild build 2>&1 | tail -5', 'swift test > log 2>&1',
                        '/usr/bin/xcodebuild build', 'x=$(swift build --show-bin-path)', 'if true; then swift build; fi',
                        'timeout 600 swift test', 'xcodebuild \\\n  -scheme A build'):
            with self.subTest(command):
                self.assertIsNotNone(self.heavy(command))

    def test_other_commands_pass(self):
        for command in ('host-build xcodebuild build', 'cd x && /u/.local/bin/host-build just test',
                        'host-build bash -c "swift build && swift test"', 'grep -rn "xcodebuild test" .',
                        'echo xcodebuild', 'xcodebuild -version', 'xcodebuild -list -json', 'just lint', 'git status',
                        'cat > s.sh <<EOF\nxcodebuild build\nEOF', "cat <<'E' > s\nswift build\nE\nls",
                        'ls # swift build', 'git commit -m "fix\nswift build\n"', 'swift --version', 'cargo fmt',
                        'python3 host_build.py swift test', 'pkill xcodebuild', 'which cargo', 'unbalanced "quote',
                        'command -v make', 'command -v ninja >/dev/null && echo y', 'xcrun --find xcodebuild', 'xcrun -f ninja',
                        'cargo run', 'swift run Server', 'mvn -v', './gradlew --stop', './gradlew tasks', 'docker buildx ls',
                        'just --show test', 'just -n build', 'make -n test', 'make -C build clean', 'ninja -t targets',
                        'cat <<\\EOF\nmake\nEOF', 'cat <<"END OF"\nmake\nEND OF', 'echo "a > b" make', 'echo $((1+2))',
                        'git commit -m "$(cat <<\'EOF\'\nsay "hi" 1) it\'s\nswift build\nEOF\n)"'):
            with self.subTest(command):
                self.assertIsNone(self.heavy(command))

    def test_shell_scripts_are_read(self):
        (self.cwd / 'gate.sh').write_text('#!/bin/bash\nset -e\nswift test\n')
        (self.cwd / 'queued.sh').write_text('#!/bin/bash\nhost-build swift test\n')
        (self.cwd / 'outer').write_text('#!/bin/zsh\nbash gate.sh\n')
        (self.cwd / 'doctor.sh').write_text('#!/bin/bash\ncommand -v xcodebuild >/dev/null || exit 1\n')
        (self.cwd / 'loop.sh').write_text('bash loop.sh\n')
        for command in ('bash gate.sh', './gate.sh', 'zsh -e gate.sh arg', './outer', 'source gate.sh', '. ./gate.sh'):
            with self.subTest(command):
                self.assertIsNotNone(self.heavy(command))
        for command in ('bash queued.sh', 'bash loop.sh', 'cat gate.sh', 'bash -n gate.sh', './gate.sh --help',
                        'bash doctor.sh', 'bash missing.sh', 'host-build bash gate.sh'):
            with self.subTest(command):
                self.assertIsNone(self.heavy(command))

    def test_user_commands_are_added(self):
        self.assertIsNone(self.heavy('pnpm build'))
        self.assertIsNotNone(self.heavy('pnpm build --prod', also=['pnpm build']))


class SetupTests(QueueCase):
    def hook(self, command, tool='Bash'):
        out = self.run_tool('--hook', input=json.dumps(
            {'tool_name': tool, 'cwd': str(self.a), 'tool_input': {'command': command}}))
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)['hookSpecificOutput'] if out.stdout else None

    def test_enforce_on_and_off_keeps_other_settings(self):
        for name in ('.claude', '.codex', '.omp/agent'):
            (self.home / name).mkdir(parents=True)
        settings = self.home / '.claude/settings.json'
        original = {'model': 'x', 'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': 'mine'}]}]}}
        settings.write_text(json.dumps(original))
        for _ in range(2):  # safe to run again
            done = self.run_tool('--setup', '--mode', 'project', '--enforce', 'on')
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(settings.read_text().count('host_build.py'), 1)
        self.assertIn('host_build.py', (self.home / '.codex/hooks.json').read_text())
        omp = self.home / '.omp/agent/hooks/pre/jp-build-queue.ts'
        self.assertTrue(omp.exists())
        self.assertTrue((self.home / '.local/bin/host-build').exists())
        self.assertEqual(self.run_tool('--enforce', 'off').returncode, 0)
        self.assertEqual(json.loads(settings.read_text()), original)
        self.assertFalse(omp.exists())

    def test_hook_denies_a_direct_build_and_names_the_fix(self):
        self.run_tool('--setup', '--mode', 'global', '--enforce', 'on')
        answer = self.hook('swift test')
        self.assertEqual(answer['permissionDecision'], 'deny')
        self.assertIn('host-build', answer['permissionDecisionReason'])
        self.assertIsNone(self.hook('git status'))

    def test_hook_allows_everything_when_enforcement_is_off(self):
        self.run_tool('--setup', '--mode', 'project', '--enforce', 'off')
        self.assertIsNone(self.hook('swift test'))

    def test_broken_settings_file_is_not_changed(self):
        (self.home / '.claude').mkdir()
        settings = self.home / '.claude/settings.json'
        settings.write_text('{broken')
        self.assertNotEqual(self.run_tool('--setup', '--mode', 'project', '--enforce', 'on').returncode, 0)
        self.assertEqual(settings.read_text(), '{broken')

    def test_setup_does_not_replace_a_foreign_command(self):
        launcher = self.home / '.local/bin/host-build'
        launcher.parent.mkdir(parents=True)
        launcher.write_text('foreign')
        self.assertNotEqual(self.run_tool('--setup', '--mode', 'project', '--enforce', 'off').returncode, 0)
        self.assertEqual(launcher.read_text(), 'foreign')

    def test_damaged_config_is_reported_and_kept(self):
        self.run_tool('--setup', '--mode', 'global', '--enforce', 'off')
        file = self.home / 'jp/build-queue/config.json'
        file.write_text('{"mode": "glob')
        self.assertIn('damaged', self.run_tool('--status').stderr)
        self.assertNotEqual(self.run_tool('--mode', 'global').returncode, 0)
        self.assertEqual(file.read_text(), '{"mode": "glob')

    def test_enforce_off_works_when_a_hook_cannot_be_removed(self):
        (self.home / '.codex').mkdir()
        self.run_tool('--setup', '--mode', 'project', '--enforce', 'on')
        self.assertIsNotNone(self.hook('swift test'))
        (self.home / '.codex/hooks.json').write_text('{x')
        self.assertNotEqual(self.run_tool('--enforce', 'off').returncode, 0)
        self.assertIsNone(self.hook('swift test'))

    def test_extra_command_can_be_removed(self):
        self.run_tool('--setup', '--mode', 'project', '--enforce', 'on')
        self.assertIn('pnpm build', self.run_tool('--also', 'pnpm build').stdout)
        self.assertIsNotNone(self.hook('pnpm build'))
        self.run_tool('--not-also', 'pnpm build')
        self.assertIsNone(self.hook('pnpm build'))

    def test_mode_change_alone_is_not_setup(self):
        self.run_tool('--mode', 'global')
        self.assertIn('--setup', self.run_tool('true').stderr)

    def test_build_works_before_setup_and_says_so(self):
        out = self.run_tool('true')
        self.assertEqual(out.returncode, 0)
        self.assertIn('--setup', out.stderr)
        self.run_tool('--setup', '--mode', 'project', '--enforce', 'off')
        self.assertNotIn('--setup', self.run_tool('true').stderr)


if __name__ == '__main__':
    unittest.main()
