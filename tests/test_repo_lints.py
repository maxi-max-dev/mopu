"""Unit and mutation tests for repository-wide architecture, schema, privacy, and UI lints."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from mopu import lints


class RepoLintTests(unittest.TestCase):
    def setUp(self):
        self.root = lints.repo_root()

    def test_all_repository_lints_pass_on_current_tree(self):
        self.assertEqual(lints.run_all(self.root), [])

    def test_ast_lint_catches_unauthorized_subprocess_and_shell_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            shutil.copytree(self.root / 'src/mopu', src / 'mopu')
            (src / 'mopu/xhs_topics.py').write_text('import subprocess\n', encoding='utf-8')
            errs = lints.check_ast_boundaries(src / 'mopu')
            self.assertTrue(any('xhs_topics.py: subprocess execution forbidden' in e for e in errs), errs)

            (src / 'mopu/xhs_topics.py').write_text('x = 1\n', encoding='utf-8')
            (src / 'mopu/setup.py').write_text(
                'import subprocess\nsubprocess.run("ls", shell=True)\n', encoding='utf-8'
            )
            errs2 = lints.check_ast_boundaries(src / 'mopu')
            self.assertTrue(any('shell=True is forbidden' in e for e in errs2), errs2)

            (src / 'mopu/setup.py').write_text(
                'def f(w):\n    w.run(host="0.0.0.0")\n', encoding='utf-8'
            )
            errs3 = lints.check_ast_boundaries(src / 'mopu')
            self.assertTrue(any('non-loopback bind' in e for e in errs3), errs3)

    def test_recipe_lint_catches_coordinate_fallback_and_multi_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            shutil.copytree(self.root / 'src/mopu/recipes', src / 'recipes')
            shutil.copytree(self.root / 'src/mopu/presets', src / 'presets')
            bad_path = src / 'recipes/xhs/device-a-1202.json'
            recipe = json.loads(bad_path.read_text(encoding='utf-8'))
            recipe['steps'][1]['x'] = 540
            recipe['steps'].append({'key': 'extra', 'kind': 'submit'})
            bad_path.write_text(json.dumps(recipe), encoding='utf-8')
            errs = lints.check_recipes_and_presets(src)
            self.assertTrue(any('coordinate fallback keys forbidden' in e for e in errs), errs)
            self.assertTrue(any('expected exactly 1 submit step' in e for e in errs), errs)

    def test_privacy_and_link_lint_catches_leaks_and_broken_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / '.gitignore').write_text((self.root / '.gitignore').read_text(encoding='utf-8'), encoding='utf-8')
            (base / 'config.example.json').write_text(
                (self.root / 'config.example.json').read_text(encoding='utf-8'), encoding='utf-8'
            )
            (base / 'NOTES.md').write_text(
                'Leak /Users/alice/.local/share/mopu/queue.json and [dead](missing.md)\n', encoding='utf-8'
            )
            errs = lints.check_privacy_and_doc_links(base)
            self.assertTrue(any('private_user_state_path' in e for e in errs), errs)
            self.assertTrue(any('broken relative link -> missing.md' in e for e in errs), errs)

    def test_duplicate_top_level_def_lint_catches_shadowed_definitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'src/mopu').mkdir(parents=True)
            (base / 'tests').mkdir(parents=True)
            (base / 'src/mopu/xhs_editor.py').write_text(
                'def visibility_state(n):\n    return None\n\ndef visibility_state(n):\n    return {}\n',
                encoding='utf-8',
            )
            errs = lints.check_no_duplicate_top_level_defs(base)
            self.assertTrue(any('duplicate top-level FunctionDef' in e and 'visibility_state' in e for e in errs), errs)

    def test_all_node_cjs_and_mjs_suites_pass(self):
        suites = [
            'tests/actions.test.cjs',
            'tests/connection.test.cjs',
            'tests/whole-review.test.cjs',
            'integrations/openclaw/bridge.test.mjs',
        ]
        proc = subprocess.run(
            ['node', '--test', *(str(self.root / s) for s in suites)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
