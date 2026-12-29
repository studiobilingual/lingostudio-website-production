#!/usr/bin/env python3
"""The publishing gate of lingostudio.ch. Spec: kitchen plans/website-publish-gate/design.md

  gate.py gate WORKDIR            decide which commit of the website repo may go live (outputs: sha, alert)
  gate.py stage WORKDIR SHA OUT   put the files of SHA that go live into the empty folder OUT

Env: GITHUB_TOKEN (read only), APPROVE_SHA (set only by the owner's "Run workflow"), GITHUB_OUTPUT, GITHUB_STEP_SUMMARY.
Nothing here runs code of the website repo. Any error or partial answer raises: the run fails, nothing is published."""
import html, json, os, re, subprocess, sys, urllib.parse, urllib.request

WORK_REPO = 'studiobilingual/lingostudio-website'
MAIN = 'main'
TIP = 'refs/heads/tip'
SHA = re.compile(r'[0-9a-f]{40}')

# ---- which files go live. A path in neither list stops the release. New kind of file = add it here by hand.
PUBLISH = re.compile(r'''
    ([\w-]+/)?[\w-]+\.html
  | (js|newspaper)/[\w.-]+\.js
  | (fonts|newspaper)/[\w-]+\.css
  | fonts/[\w-]+\.woff2 | (fonts|js)/LICENSE-[\w-]+\.txt
  | images/[\w-]+\.(png|webp|jpg|svg)
  | [\w-]+\.(png|ico) | (favicon[\w-]*|android-chrome-[\w-]+|apple-touch-icon)\.(?P<ext>png|ico)\.(?P=ext)
  | audio/letters/[\w-]+\.mp3
  | (lernen/)?(robots\.txt|sitemap\.xml) | site\.webmanifest
  | _redirects | _headers
  | functions/api/[\w-]+\.js''', re.X | re.A)
IGNORE = re.compile(r'\.github/.*|.*\.md|\.gitignore|config\.yml_|images/\.gitkeep', re.S)
# runs on the server or changes where visitors are sent: only the owner's approval publishes a change here
OWNER_ONLY = re.compile(r'functions/.*|_redirects|_headers', re.S)

# ---- the inspector. Only an official GitHub Review counts: anyone can write a comment that looks like a report, and only
# the inspector's account can submit a review in its own name. Same rule as the app gate (app-release-locks).
INSPECTOR_LOGINS = ('erovadia10',)
DECIDING = ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED')      # COMMENTED and PENDING decide nothing


class GateError(Exception):
    """Can't decide: the run fails."""


class Blocked(GateError):
    """This commit may not go live by itself."""


# ---------- git ----------
def git(repo, *args, stdin=None, env=None, ok=(0,), raw=False):
    r = subprocess.run(['git', '-C', repo, *args], input=stdin, capture_output=True,
                       env={**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', **(env or {})})
    if r.returncode not in ok:
        raise GateError(f'git {args[0]} failed: {r.stderr.decode(errors="replace").strip()[:300]}')
    return r.stdout if raw else r.stdout.decode()


def fetch(work, url):
    """The main branch with its full history, into a bare repo. The website repo is public: no token needed."""
    git('.', 'init', '-q', '--bare', work)
    git(work, 'fetch', '-q', '--no-tags', url, f'+refs/heads/{MAIN}:{TIP}', env={'GIT_TERMINAL_PROMPT': '0'})


def history(work):
    return git(work, 'rev-list', '--first-parent', TIP).split()


def tree(work, rev):
    """{path: (mode, blob)}"""
    out = {}
    for entry in git(work, 'ls-tree', '-r', '-z', rev).split('\0')[:-1]:
        meta, path = entry.split('\t', 1)
        mode, _, blob = meta.split()
        out[path] = (mode, blob)
    return out


def changed(work, a, b):
    """Paths that differ between two commits."""
    old, new = tree(work, a), tree(work, b)
    return sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))


def site_files(work, rev):
    """{path: blob} of the files that go live. A link or a file that is on no list raises Blocked."""
    files = {}
    for path, (mode, blob) in tree(work, rev).items():
        if mode not in ('100644', '100755'):
            raise Blocked(f'קישור או סוג קובץ אסור: {path}')
        if PUBLISH.fullmatch(path):
            files[path] = blob
        elif not IGNORE.fullmatch(path):
            raise Blocked(f'קובץ שלא ברשימת המותר: {path}')
    if 'index.html' not in files:
        raise Blocked('חסר index.html')
    return files


def text(work, blob):
    return git(work, 'cat-file', 'blob', blob, raw=True).decode('utf-8', 'replace')


# ---------- the rating update (a bot commits it straight to main) ----------
RATING, COUNT = r'[1-5](?:\.\d)?', r'\d{1,5}'


def without_ratings(html):
    for cls, value in (('g-rating', RATING), ('g-count', COUNT)):
        html = re.sub(rf'(<[^<>]*\bclass="[^"<>]*\b{cls}\b[^"<>]*"[^<>]*>){value}(<)', r'\1N\2', html)

    def ld(m):
        body = m[2]
        for key, value in (('ratingValue', RATING), ('ratingCount', COUNT), ('reviewCount', COUNT)):
            body = re.sub(rf'("{key}"\s*:\s*)(?:"{value}"|{value})(?=\s*[,}}\n])', r'\1N', body)
        return m[1] + body + m[3]
    return re.sub(r'(<script[^<>]*type="application/ld\+json"[^<>]*>)(.*?)(</script>)', ld, html, flags=re.S)


def only_ratings(work, parent, sha):
    """True when the only change is the rating numbers inside existing html pages."""
    old, new = tree(work, parent), tree(work, sha)
    for path in changed(work, parent, sha):
        if not path.endswith('.html') or path not in old or path not in new or old[path][0] != new[path][0]:
            return False
        a, b = (git(work, 'cat-file', 'blob', t[path][1], raw=True) for t in (old, new))
        try:
            if without_ratings(a.decode()) != without_ratings(b.decode()):
                return False
        except UnicodeDecodeError:
            return False
    return True


# ---------- new outside addresses ----------
URL = re.compile(r'''(?:(?:https?|wss?):/*|//)[^\s'"`<>()\\]+''', re.I)
OWN = {'lingostudio.ch', 'www.lingostudio.ch', 'schema.org', 'www.w3.org'}
SCANNED = ('.html', '.js', '.css', '.webmanifest', '.svg')


def is_outside(url):
    """An address on a host that is not ours. Protocol-relative text counts only when it looks like a host."""
    try:
        parts = urllib.parse.urlsplit(url if not url.startswith('//') else 'https:' + url)
        host = parts.hostname or ''
        if url.lower().startswith(('http:', 'https:', 'ws:', 'wss:')) and not host:      # https:evil.example
            host = urllib.parse.urlsplit('https://' + url.split(':', 1)[1].lstrip('/')).hostname or ''
    except ValueError:
        return True
    return ('.' in host or ':' in host) and host.lower() not in OWN


def outside_addresses(work, files):
    """Addresses a page can load from or send to, query included. Plain <a href> links don't count.
    A tripwire against mistakes, not against code that hides an address on purpose."""
    found = set()
    for path, blob in files.items():
        if not path.endswith(SCANNED) or path.startswith('functions/'):
            continue
        body = text(work, blob)
        if path.endswith(('.html', '.svg')):
            body = re.sub(r'(<a\b[^<>]*?)\shref\s*=\s*("[^"]*"|\'[^\']*\')', r'\1', body, flags=re.I)
            body = html.unescape(body)
        body = body.replace('\\', '/')                     # browsers read /\host and https:\\host as addresses
        found |= {u for u in URL.findall(body) if is_outside(u)}
    return found


def owner_only(work, base, sha):
    """Why the change from what is live to sha waits for the owner even when it is approved."""
    why = [f'קוד שרת או הפניות: {p}' for p in changed(work, base, sha) if OWNER_ONLY.fullmatch(p)]
    new = outside_addresses(work, site_files(work, sha)) - outside_addresses(work, site_files(work, base))
    return why + [f'כתובת חיצונית חדשה: {u}' for u in sorted(new)]


# ---------- GitHub ----------
class Api:
    def __init__(self, token):
        self.token = token

    def call(self, path):
        req = urllib.request.Request(f'https://api.github.com/repos/{WORK_REPO}/{path}',
                                     headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'publish-gate'})
        req.add_unredirected_header('Authorization', f'Bearer {self.token}')
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)


def pages(api, path):
    """Every item, page by page."""
    items, page = [], 1
    while True:
        batch = api.call(f'{path}?per_page=100&page={page}')
        if not isinstance(batch, list):
            raise GateError(f'{path}: no list in the answer')
        items += batch
        if len(batch) < 100:
            break
        page += 1
    return items


def review_problem(reviews, head):
    """None only if the inspector's latest deciding review is APPROVED and is on this head."""
    mine = [r for r in reviews if (r['user'] or {}).get('login') in INSPECTOR_LOGINS and r['state'] in DECIDING]
    if not mine:
        return 'אין Review של המפקח'
    last = max(mine, key=lambda r: (r['submitted_at'], r['id']))
    if last['state'] != 'APPROVED':
        return f'ה-Review האחרון של המפקח הוא {last["state"]}'
    if last['commit_id'] != head:
        return f'האישור של המפקח הוא על {last["commit_id"][:7]}'
    return None


def check_commit(work, api, sha):
    """Raises Blocked unless sha changes nothing that is published, changes only rating numbers,
    or is the untouched merge of a PR whose head the inspector approved."""
    parents = git(work, 'rev-list', '--parents', '-n1', sha).split()[1:]
    if parents and all(IGNORE.fullmatch(p) for p in changed(work, parents[0], sha)):
        return
    if len(parents) == 1 and only_ratings(work, parents[0], sha):
        return
    if len(parents) != 2:
        raise Blocked('לא commit מיזוג (דחיפה ישירה, squash או rebase)')
    merged = [p for p in pages(api, f'commits/{sha}/pulls')
              if p['merge_commit_sha'] == sha and p['merged_at'] and p['base']['ref'] == MAIN]
    pr = merged and api.call(f'pulls/{merged[0]["number"]}')
    if not pr or pr['merged'] is not True:
        raise Blocked('לא מיזוג של בקשה לענף הראשי')
    if pr['head']['sha'] != parents[1]:
        raise Blocked('ההורה השני אינו ה-head של הבקשה')
    # exit 1 = conflict: more lines follow the tree, so the comparison fails
    result = git(work, 'merge-tree', '--write-tree', '--no-messages', *parents, ok=(0, 1)).strip()
    if result != git(work, 'rev-parse', f'{sha}^{{tree}}').strip():
        raise Blocked('תוכן ה-commit שונה ממיזוג רגיל של הבקשה')
    if pr['draft']:
        raise Blocked('טיוטה')
    head = pr['head']['sha']
    problem = review_problem(pages(api, f'pulls/{pr["number"]}/reviews'), head)
    if problem:
        raise Blocked(f'אין אישור מפקח על {head[:7]}: {problem}')


# ---------- the two commands ----------
def evaluate(work, api, base):
    """(last commit that may go live by itself, problem). problem = None or (sha, reasons). Stops at the first failure."""
    commits = history(work)
    if base not in commits:
        raise GateError(f'{base} is not in the history of {MAIN}')
    good, problem = base, None
    for sha in commits[:commits.index(base)][::-1]:
        try:
            check_commit(work, api, sha)
        except Blocked as e:
            return good, problem or (sha, [str(e)])
        try:
            why = owner_only(work, base, sha)
        except Blocked as e:            # a bad file: a later commit without it may pass
            problem = problem or (sha, [str(e)])
            continue
        if why:                         # stays in the diff from what is live, unless a later commit takes it back
            problem = problem or (sha, why)
            continue
        good, problem = sha, None
    return good, problem


def approved(work, sha):
    """The owner named this commit. It must be on main, and its files must still be on the list."""
    if not SHA.fullmatch(sha) or sha not in history(work):
        raise GateError('APPROVE_SHA is not a full commit id on main')
    site_files(work, sha)
    return sha


def waiting(work, api, good, tip):
    """Everything an approval of tip would publish beyond good: every reason, every file. Nothing is left out silently."""
    reasons = []
    for sha in history(work)[:history(work).index(good)][::-1]:
        try:
            check_commit(work, api, sha)
        except Blocked as e:
            reasons.append(f'commit {sha[:7]}: {e}')
    try:
        reasons = owner_only(work, good, tip) + reasons
        files = site_files(work, tip)
    except Blocked as e:
        return [f'אי אפשר לאשר את הגרסה האחרונה: {e}'], []
    before = tree(work, good)
    return reasons, [p for p in changed(work, good, tip) if p in files or (p in before and PUBLISH.fullmatch(p))]


def clean(s):
    return re.sub(r'[^\w ./:;,()=-]', '?', s)[:200]      # names and addresses are not trusted


def read(path):
    try:
        with open(path, encoding='ascii') as f:
            return f.read().strip()
    except FileNotFoundError:
        return ''


def gate(work, api, approve=''):
    """(outputs, summary lines). sha = publish it. alert = something is waiting (the run turns red, every time).
    hold = 'yes' after the owner went back to an older version: nothing publishes by itself until the owner moves forward."""
    base = read('published.txt')
    if not SHA.fullmatch(base):
        raise GateError('published.txt must hold the full id of the commit that is live')
    tip = history(work)[0]
    out = {}
    if approve:
        good, problem = approved(work, approve), None
        commits = history(work)
        if good != base and base in commits:
            out['hold'] = 'yes' if commits.index(good) > commits.index(base) else 'no'
        elif good == tip:
            out['hold'] = 'no'
    elif read('hold.txt') == 'yes':
        out['alert'] = tip
        return out, [f'באוויר: `{base}`', 'עצור: חזרת לגרסה קודמת. דבר לא מתפרסם לבד עד שתאשר גרסה חדשה יותר.',
                     f'לפרסום: Run workflow, ולהדביק `{tip}`']
    else:
        good, problem = evaluate(work, api, base)
    lines = [f'באוויר: `{base}`', f'הענף הראשי: `{tip}`']
    if good != base or approve:         # an explicit approval always uploads, also of what is already live
        out['sha'] = good
        lines.append(f'מתפרסם: `{good}`')
    if problem:
        reasons, files = waiting(work, api, good, tip)
        lines += [f'**מחכה מאז `{problem[0]}`.** אישור מפרסם את כל מה שמתחת, לא רק את הסיבה הראשונה.',
                  f'### סיבות ({len(reasons)})'] + [f'- {clean(r)}' for r in reasons[:100]]
        if len(reasons) > 100:
            lines.append(f'ועוד {len(reasons) - 100} סיבות. לא לאשר בלי לראות את כולן בקישור.')
        lines += [f'### קבצים שמשתנים ({len(files)})'] + [f'- {clean(p)}' for p in files[:100]]
        if len(files) > 100:
            lines.append(f'ועוד {len(files) - 100} קבצים.')
        lines += [f'[מה השתנה](https://github.com/{WORK_REPO}/compare/{good}...{tip})',
                  f'לפרסום באישורך: Run workflow, ולהדביק `{tip}`']
        out['alert'] = problem[0]
    return out, lines


def stage(work, sha, target):
    files = site_files(work, sha)
    os.makedirs(target, exist_ok=True)
    if os.listdir(target):
        raise GateError(f'{target} is not empty')
    for path, blob in files.items():
        dest = os.path.join(target, *path.split('/'))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'xb') as f:
            f.write(git(work, 'cat-file', 'blob', blob, raw=True))
    return len(files)


def main(argv):
    env = os.environ
    command, work = argv[0], argv[1]
    fetch(work, f'https://github.com/{WORK_REPO}.git')
    if command == 'gate':
        out, lines = gate(work, Api(env['GITHUB_TOKEN']), env.get('APPROVE_SHA', '').strip())
        with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
            f.writelines(f'{k}={v}\n' for k, v in out.items())
        with open(env['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write('\n\n'.join(lines) + '\n')
        print('\n'.join(lines))
    elif command == 'stage':
        if not SHA.fullmatch(argv[2]) or argv[2] not in history(work):
            raise GateError('not a commit on main')
        print(f'{stage(work, argv[2], argv[3])} files')
    else:
        raise GateError(f'unknown command {command}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
