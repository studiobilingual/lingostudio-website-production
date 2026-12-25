#!/usr/bin/env python3
"""Tests of gate.py on real temporary git repos, with fake GitHub answers. No network.  Run: python3 -m unittest test_gate"""
import json, os, subprocess, tempfile, unittest

import gate as g

PAGE = ('<html><body><a href="https://example.com/x">link</a><span class="g-rating">5.0</span> (<span class="g-count">22</span>)\n'
        '<script type="application/ld+json">{"ratingValue": "5.0", "ratingCount": 22}</script></body></html>\n')


class Fake:
    def __init__(self):
        self.prs, self.by_commit = {}, {}

    def call(self, path):
        parts = path.split('?')[0].split('/')
        if parts[0] == 'commits':
            return self.by_commit.get(parts[1], [])
        if parts[0] == 'pulls' and len(parts) == 2:
            return self.prs[int(parts[1])]['pr']
        return self.prs[int(parts[1])][parts[2] if parts[0] == 'pulls' else 'comments']


class Site(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.src, self.work = os.path.join(self.dir, 'src'), os.path.join(self.dir, 'work')
        self.api, self.number = Fake(), 0
        self.git('init', '-q', '-b', 'main', self.src, repo=self.dir)
        self.base = self.commit({'index.html': PAGE, 'functions/api/contact.js': "const U='https://script.google.com/macros/s/A/exec';\n",
                                 '_redirects': '/a /b 301\n', 'README.md': 'x\n'})
        self.old = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, self.old)
        self.put('published.txt', self.base)

    def git(self, *args, repo=None):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
               'GIT_COMMITTER_EMAIL': 't@t', 'GIT_CONFIG_GLOBAL': os.devnull}
        return subprocess.run(['git', '-C', repo or self.src, *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def put(self, name, value):
        with open(os.path.join(self.dir, name), 'w') as f:
            f.write(value + '\n')

    def commit(self, files):
        for path, body in files.items():
            full = os.path.join(self.src, path)
            if body is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'w') as f:
                f.write(body)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'c')
        return self.git('rev-parse', 'HEAD')

    def pr(self, files, review='APPROVED', draft=False):
        self.number += 1
        self.git('checkout', '-q', '-b', f'b{self.number}')
        head = self.commit(files)
        self.git('checkout', '-q', 'main')
        self.git('merge', '-q', '--no-ff', '-m', 'merge', f'b{self.number}')
        sha = self.git('rev-parse', 'HEAD')
        self.api.by_commit[sha] = [{'number': self.number, 'merge_commit_sha': sha, 'merged_at': 'now', 'base': {'ref': 'main'}}]
        self.api.prs[self.number] = {'comments': [], 'reviews': [] if review is None else [self.review(head, review)],
                                     'pr': {'number': self.number, 'merged': True, 'draft': draft, 'head': {'sha': head}}}
        return sha

    def review(self, head, state='APPROVED', login='erovadia10', at=1):
        return {'id': at, 'state': state, 'commit_id': head, 'user': {'login': login}, 'submitted_at': f'2026-01-0{at}T00:00:00Z'}

    def run_gate(self, approve=''):
        subprocess.run(['rm', '-rf', self.work], check=True)
        g.git('.', 'init', '-q', '--bare', self.work)
        g.git(self.work, 'fetch', '-q', self.src, '+refs/heads/main:refs/heads/tip')
        return g.gate(self.work, self.api, approve)

    def assertPublishes(self, sha, approve=''):
        out, lines = self.run_gate(approve)
        self.assertEqual(out.get('sha'), sha, lines)

    def assertWaits(self, sha, word):
        out, lines = self.run_gate()
        self.assertNotIn('sha', out, lines)
        self.assertEqual(out.get('alert'), sha, lines)
        self.assertIn(word, '\n'.join(lines))

    # ---- what a run with no commit id publishes
    def test_nothing_new(self):
        self.assertEqual(self.run_gate()[0], {})

    def test_approved_merge(self):
        self.assertPublishes(self.pr({'index.html': PAGE + '<p>hi</p>\n'}))

    def test_ratings_only_direct_commit(self):
        self.assertPublishes(self.commit({'index.html': PAGE.replace('22', '23')}))

    def test_ratings_written_as_the_bot_writes_them(self):
        self.assertPublishes(self.commit({'index.html': PAGE.replace('"ratingValue": "5.0"', '"ratingValue": 4.9')}))

    def test_readme_direct_commit_changes_nothing(self):
        self.commit({'README.md': 'y\n'})
        out, _ = self.run_gate()
        self.assertNotIn('alert', out)

    def test_plain_link_is_not_an_address(self):
        self.assertPublishes(self.pr({'index.html': PAGE + '<a href="https://other.example.org/">o</a>\n'}))

    # ---- what waits
    def test_direct_commit(self):
        self.assertWaits(self.commit({'index.html': PAGE + '<p>x</p>\n'}), 'לא commit מיזוג')

    def test_ratings_plus_something_else(self):
        self.assertWaits(self.commit({'index.html': PAGE.replace('22', '23') + '<p>x</p>\n'}), 'לא commit מיזוג')

    def test_rating_slot_holding_code(self):
        self.assertWaits(self.commit({'index.html': PAGE.replace('>22<', '><img src=x onerror=a()><')}), 'לא commit מיזוג')

    def test_rating_out_of_range(self):
        self.assertWaits(self.commit({'index.html': PAGE.replace('>5.0<', '>9.0<')}), 'לא commit מיזוג')

    def test_no_review(self):
        self.assertWaits(self.pr({'index.html': PAGE + 'x\n'}, review=None), 'אין אישור מפקח')

    def test_changes_requested(self):
        self.assertWaits(self.pr({'index.html': PAGE + 'x\n'}, review='CHANGES_REQUESTED'), 'אין אישור מפקח')

    def reviewed(self, *reviews):
        """A merged PR with these reviews, each (state, login, on the head or on an older commit)."""
        sha = self.pr({'index.html': PAGE + 'x\n'}, review=None)
        head = self.api.prs[self.number]['pr']['head']['sha']
        self.api.prs[self.number]['reviews'] = [self.review(head if on_head else self.base, state, login, at)
                                                for at, (state, login, on_head) in enumerate(reviews, 1)]
        return sha

    def test_another_account_does_not_count(self):
        self.assertWaits(self.reviewed(('APPROVED', 'erovadia9-debug', True)), 'אין אישור מפקח')

    def test_approval_of_an_older_commit(self):
        self.assertWaits(self.reviewed(('APPROVED', 'erovadia10', False)), 'אין אישור מפקח')

    def test_a_later_change_request_wins(self):
        self.assertWaits(self.reviewed(('APPROVED', 'erovadia10', True), ('CHANGES_REQUESTED', 'erovadia10', True)),
                         'אין אישור מפקח')

    def test_dismissed_approval(self):
        self.assertWaits(self.reviewed(('DISMISSED', 'erovadia10', True)), 'אין אישור מפקח')

    def test_a_later_comment_review_changes_nothing(self):
        self.assertPublishes(self.reviewed(('APPROVED', 'erovadia10', True), ('COMMENTED', 'erovadia10', True)))

    def test_nothing_unlocked_is_installed(self):
        root = os.path.dirname(os.path.abspath(g.__file__))
        with open(os.path.join(root, '.github/workflows/release.yml')) as f:
            yml = f.read()
        self.assertNotIn('npm install', yml)
        self.assertEqual(yml.count('npm ci --ignore-scripts'), 2)
        with open(os.path.join(root, 'package-lock.json')) as f:
            lock = json.load(f)['packages']
        self.assertEqual(lock['node_modules/wrangler']['version'], '4.176.2')
        self.assertTrue(all(v.get('integrity') for k, v in lock.items() if k))

    def test_workflow_runs_only_by_hand(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(g.__file__)), '.github/workflows/release.yml')) as f:
            triggers = f.read().split('\non:\n')[1].split('\npermissions:')[0]
        keys = [l.strip() for l in triggers.splitlines() if l.startswith('  ') and l[2] not in ' #']
        self.assertEqual(keys, ['workflow_dispatch:'])

    def test_draft(self):
        self.assertWaits(self.pr({'index.html': PAGE + 'x\n'}, draft=True), 'טיוטה')

    def test_edited_merge_commit(self):
        sha = self.pr({'index.html': PAGE + 'x\n'})
        with open(os.path.join(self.src, 'index.html'), 'a') as f:
            f.write('slipped in\n')
        self.git('commit', '-q', '-a', '--amend', '--no-edit')
        new = self.git('rev-parse', 'HEAD')
        self.api.by_commit[new] = [{**self.api.by_commit[sha][0], 'merge_commit_sha': new}]
        self.assertWaits(new, 'שונה ממיזוג')

    def test_approved_server_code_still_waits(self):
        self.assertWaits(self.pr({'functions/api/contact.js': "const U='https://script.google.com/macros/s/A/exec';//2\n"}), 'קוד שרת')

    def test_approved_redirect_still_waits(self):
        self.assertWaits(self.pr({'_redirects': '/a https://bad.example.com 301\n'}), 'קוד שרת')

    def test_new_script_address_waits(self):
        self.assertWaits(self.pr({'index.html': PAGE + '<script src="https://evil.example.com/a.js"></script>\n'}), 'כתובת חיצונית')

    def test_new_form_target_on_a_known_host_waits(self):
        self.assertWaits(self.pr({'index.html': PAGE + '<script>fetch("https://script.google.com/macros/s/B/exec")</script>\n'}),
                         'כתובת חיצונית')

    def test_addresses_that_slipped_the_first_version(self):
        base = os.path.join(self.dir, 'b')
        for i, body in enumerate([
                '<script data-type="application/ld+json" src="https://evil.example/x.js"></script>',
                '<!-- <script type="application/ld+json"> --><script src="https://evil.example/x.js"></script>',
                '<form action="https://lingostudio.ch:443@evil.example/c"></form>',
                '<script src="http://203.0.113.7/x.js"></script>',
                '<script src="/\\evil.example/x.js"></script>',
                '<script src="https:evil.example/x.js"></script>',
                '<img src="https:&#47;&#47;evil.example/p">']):
            with self.subTest(body):
                self.setUp()
                self.assertWaits(self.pr({'index.html': PAGE + body + '\n'}), 'כתובת חיצונית')

    def test_new_query_on_a_known_address_waits(self):
        sha = self.pr({'index.html': PAGE + '<img src="https://img.example.com/a?v=1">\n'})
        self.put('published.txt', sha)
        self.assertWaits(self.pr({'index.html': PAGE + '<img src="https://img.example.com/a?v=2">\n'}), 'כתובת חיצונית')

    def test_svg_is_scanned(self):
        self.assertWaits(self.pr({'images/x.svg': '<svg><script href="https://evil.example/x.js"/></svg>\n'}), 'כתובת חיצונית')

    def test_a_js_comment_is_not_an_address(self):
        self.assertPublishes(self.pr({'index.html': PAGE + '<script>var a=1; //done\n</script>\n'}))

    def test_summary_names_everything_the_offered_commit_holds(self):
        self.commit({'index.html': PAGE + '<!-- small -->\n'})
        tip = self.commit({'functions/api/contact.js': 'export const x = 1;\n'})
        out, lines = self.run_gate()
        summary = '\n'.join(lines)
        for word in ('functions/api/contact.js', 'קוד שרת', tip[:7], 'index.html'):
            self.assertIn(word, summary)

    def test_approving_what_is_live_still_uploads(self):
        self.assertPublishes(self.base, approve=self.base)

    def test_forbidden_file(self):
        self.assertWaits(self.pr({'wrangler.toml': 'x\n'}), 'לא ברשימת המותר')

    def test_worker_file(self):
        self.assertWaits(self.pr({'_worker.js': 'x\n'}), 'לא ברשימת המותר')

    def test_a_later_good_commit_does_not_carry_a_stuck_one(self):
        first = self.commit({'index.html': PAGE + 'direct\n'})
        self.pr({'index.html': PAGE + 'direct\nmore\n'})
        self.assertWaits(first, 'לא commit מיזוג')

    def test_every_run_with_something_waiting_is_red(self):
        sha = self.commit({'index.html': PAGE + 'x\n'})
        self.assertWaits(sha, 'לא commit מיזוג')
        self.assertWaits(sha, 'לא commit מיזוג')

    # ---- the owner
    def test_owner_approves(self):
        sha = self.commit({'index.html': PAGE + 'x\n'})
        self.assertPublishes(sha, approve=sha)

    def test_approval_must_be_a_full_id_on_main(self):
        for bad in ('main', self.base[:7], '0' * 40):
            with self.assertRaises(g.GateError):
                self.run_gate(bad)

    def test_owner_cannot_approve_forbidden_files(self):
        sha = self.commit({'wrangler.toml': 'x\n'})
        with self.assertRaises(g.Blocked):
            self.run_gate(sha)

    def test_going_back_holds(self):
        new = self.pr({'index.html': PAGE + 'x\n'})
        self.put('published.txt', new)
        out, _ = self.run_gate(self.base)
        self.assertEqual((out['sha'], out['hold']), (self.base, 'yes'))
        self.put('published.txt', self.base)
        self.put('hold.txt', 'yes')
        self.assertEqual(self.run_gate()[0], {'alert': new})
        out, _ = self.run_gate(new)
        self.assertEqual((out['sha'], out['hold']), (new, 'no'))

    def test_stage_takes_only_published_files(self):
        self.run_gate()
        target = os.path.join(self.dir, 'site')
        g.stage(self.work, self.base, target)
        found = sorted(os.path.relpath(os.path.join(d, f), target) for d, _, fs in os.walk(target) for f in fs)
        self.assertEqual(found, ['_redirects', 'functions/api/contact.js', 'index.html'])


if __name__ == '__main__':
    unittest.main()
