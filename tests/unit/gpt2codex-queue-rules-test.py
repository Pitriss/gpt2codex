#!/usr/bin/env python3
"""Exercise the local command-rule editor against disposable projects."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import gpt2codex_queue_rules as rules


FORBIDDEN = {'prefix': ['printf', 'a "quoted" value', '', 'žluťoučký\\text'],
             'decision': 'forbidden'}
PROMPT = {'prefix': ['git', '-C', 'with space', 'status'], 'decision': 'prompt'}
CODEX = shutil.which('codex')


class ProjectFixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get('TMPDIR', '.tmp'), prefix='g2c-rules-test-'))).absolute()
        self.root = self.base / 'project'
        self.root.mkdir()
        self.target = self.root / rules.LOCATION

    def load(self, **kwargs):
        return rules.settings(CODEX or '/fixture/codex', self.root, self.base, **kwargs)

    def save(self, rows, revision, **kwargs):
        return self.load(rows=rows, revision=revision, **kwargs)


class RulesTests(ProjectFixture):
    def test_default_and_invalid_input(self):
        revision = self.load()['revision']
        self.assertEqual(self.save([], revision)['rules'], [])
        self.assertFalse((self.root / '.codex').exists())
        for row in ('prefix_rule(pattern=["git"], decision="allow")',
                    {'prefix': ['git', 'foo\nbar'], 'decision': 'forbidden'},
                    {'prefix': ['git; touch foo'], 'decision': 'forbidden'},
                    {'prefix': ['git'], 'decision': 'allow'},
                    {'prefix': [['git']], 'decision': 'prompt'}):
            with self.subTest(row=row), self.assertRaises(rules.RulesError):
                self.save([row], revision)
        self.assertFalse((self.root / '.codex').exists())

    def test_revision_conflicts_and_preserves_other_files(self):
        self.target.parent.mkdir(parents=True)
        foreign = self.target.with_name('default.rules')
        foreign.write_bytes(b'# foreign\n')
        config = self.root / '.codex/config.toml'
        config.write_bytes(b'# existing\n')
        old = self.load()['revision']
        with patch.object(rules, 'verify'), patch.object(rules, 'check_native'):
            edited = self.save([PROMPT, FORBIDDEN], old)
            self.assertEqual(edited, self.load())
            self.assertEqual(self.target.read_bytes(), rules.render(rules.normalize([PROMPT, FORBIDDEN])))
            with self.assertRaisesRegex(rules.RulesError, 'mezitím'):
                self.save([], old)
            self.target.chmod(0o640)
            with self.assertRaisesRegex(rules.RulesError, 'mezitím'):
                self.save([], edited['revision'])
            rev = self.load()['revision']
            updated = self.save([{**FORBIDDEN, 'decision': 'default'}, PROMPT], rev)
            self.assertEqual(updated['rules'], [PROMPT])
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)
            self.assertEqual(self.save([], updated['revision'])['rules'], [])
        self.assertFalse(self.target.exists())
        self.assertEqual(foreign.read_bytes(), b'# foreign\n')
        self.assertEqual(config.read_bytes(), b'# existing\n')

    def test_cannot_reuse_absent_revision_at_another_root(self):
        rev = self.load()['revision']
        other = self.base / 'another'
        other.mkdir()
        with self.assertRaisesRegex(rules.RulesError, 'mezitím'):
            rules.settings('/fixture/codex', other, self.base, rows=[FORBIDDEN], revision=rev)
        self.assertFalse((other / '.codex').exists())

    def test_unknown_content_and_symlinks_are_preserved(self):
        self.target.parent.mkdir(parents=True)
        foreign = b'prefix_rule(pattern=["git"], decision="allow")\n'
        self.target.write_bytes(foreign)
        with self.assertRaisesRegex(rules.RulesError, 'neznámý obsah'):
            self.load()
        self.assertEqual(self.target.read_bytes(), foreign)
        rules.launch_check('/fixture/codex', self.root, self.base)
        self.target.unlink()
        other = self.base / 'other'
        other.write_bytes(foreign)
        self.target.symlink_to(other)
        with self.assertRaises(rules.RulesError):
            self.load()
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(other.read_bytes(), foreign)

    def test_tracked_collision(self):
        (self.root / '.git').touch()
        revision = self.load()['revision']
        git = subprocess.CompletedProcess([], 0, b'.codex/rules/gpt2codex.rules\0')
        with patch.object(rules.subprocess, 'run', return_value=git) as run:
            with self.assertRaisesRegex(rules.RulesError, 'Git'):
                self.save([PROMPT], revision)
        self.assertIn('ls-files', run.call_args.args[0])
        self.assertFalse(self.target.exists())

    def test_claim_check_rejects_invalid_managed_file(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(rules.HEADER + b'invalid\n')
        with self.assertRaisesRegex(rules.RulesError, 'neznámý obsah'):
            rules.launch_check('/fixture/codex', self.root, self.base)

    def test_revision_rechecked_after_validation(self):
        with patch.object(rules, 'check_native'), patch.object(rules, 'verify') as verify:
            revision = self.load()['revision']
            foreign = b'# local edit during policy verification\n'
            verify.side_effect = lambda *args, **kwargs: self.target.write_bytes(foreign)
            with self.assertRaisesRegex(rules.RulesError, 'mezitím'):
                self.save([PROMPT], revision)
            self.assertEqual(self.target.read_bytes(), foreign)


@unittest.skipUnless(CODEX, 'Codex CLI unavailable')
class NativeTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.home = self.base / 'home'
        (self.home / '.codex').mkdir(parents=True)
        self.config = self.home / '.codex/config.toml'
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.home), 'TMPDIR': str(self.base)}
        self.trust('trusted')

    def trust(self, level):
        self.config.write_text(f'[projects.{json.dumps(str(self.root))}]\ntrust_level = "{level}"\n')

    def test_real_native_match_and_loader_layers(self):
        self.assertFalse((self.root / '.git').exists())
        result = self.save([FORBIDDEN, PROMPT], self.load()['revision'], env=self.env)
        self.assertEqual(result['status'], '')
        self.assertEqual(self.load(env=self.env), result)
        self.assertIn(self.target, rules.active_policy_files(CODEX, self.root, self.base, env=self.env))
        for argv, decision in [(FORBIDDEN['prefix'], 'forbidden'), (PROMPT['prefix'], 'prompt'),
                               (['printf', 'different'], None)]:
            checked = json.loads(rules.check_native(CODEX, self.root, [self.target], argv, env=self.env))
            if decision is None:
                self.assertEqual(checked['matchedRules'], [])
            else:
                self.assertEqual(checked['decision'], decision)
        self.trust('untrusted')
        self.assertIn('vypnutá', self.load(env=self.env)['status'])
        with self.assertRaisesRegex(rules.RulesError, 'vypnutá'):
            rules.launch_check(CODEX, self.root, self.base, env=self.env)
        self.assertEqual(self.save([], result['revision'], env=self.env)['rules'], [])

    def test_untrusted_first_save_and_combined_parse_failure(self):
        revision = self.load()['revision']
        self.trust('untrusted')
        with self.assertRaisesRegex(rules.RulesError, 'vypnutá'):
            self.save([PROMPT], revision, env=self.env)
        self.assertFalse((self.root / '.codex').exists())
        self.trust('trusted')
        self.target.parent.mkdir(parents=True)
        foreign = self.target.with_name('foreign.rules')
        foreign.write_text('invalid syntax !!!\n')
        with self.assertRaisesRegex(rules.RulesError, 'execpolicy'):
            self.save([PROMPT], revision, env=self.env)
        self.assertFalse(self.target.exists())
        self.assertEqual(foreign.read_text(), 'invalid syntax !!!\n')


if __name__ == '__main__':
    unittest.main()
