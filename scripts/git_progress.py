# SPDX-License-Identifier: AGPL-3.0-only
"""Reconcile Git evidence for completed dispatches, including later Desktop turns."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

import bridge_sessions as sessions
from bridge_config import COMPONENTS, PREFIX, REPOS, ROUTES
from bridge_platform import require_tool

LABELS = ({**{name: spec['name'] for name, spec in COMPONENTS.items()}, 'index': '索引'}
          if COMPONENTS else {'desktop': '客户端', 'server': '服务端', 'index': '索引'})
SHA = re.compile('[0-9a-f]{40}')


def git(repo, *args):
    """Only query existing objects, refs and the configured remote. Never fetch or change refs."""
    try:
        p = subprocess.run([require_tool('git'), '--no-replace-objects', '-C', str(repo), *args],
                           capture_output=True, encoding='utf-8', errors='replace', timeout=12,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                           env=dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0',
                                    GCM_INTERACTIVE='never', GIT_OPTIONAL_LOCKS='0'))
    except (OSError, subprocess.TimeoutExpired) as err:
        raise RuntimeError('Git 状态检查超时或不可用') from err
    if p.returncode:
        if args[0] == 'merge-base' and p.returncode in (1, 128):
            # 128 includes objects not available locally. This is never proof of a merge.
            return None if p.returncode == 128 else False
        raise RuntimeError(f'无法核对 Git {args[0]}')
    return True if args[0] == 'merge-base' else p.stdout.rstrip('\n')


def heads(output):
    result = {}
    for line in output.splitlines():
        sha, sep, ref = line.partition('\trefs/heads/')
        if not sep or not SHA.fullmatch(sha) or not ref or ref in result:
            raise RuntimeError('无法确认 Git 分支信息')
        result[ref] = sha
    return result


def worktrees(output):
    """Use the baseline repository's own registry, not untrusted directories or session.code."""
    result = {}
    for entry in output.split('\0\0'):
        values = dict(line.split(' ', 1) for line in entry.split('\0') if ' ' in line)
        ref = values.get('branch', '')
        if (ref.startswith('refs/heads/') and SHA.fullmatch(values.get('HEAD', ''))
                and 'worktree' in values and 'prunable' not in values):
            result[Path(values['worktree']).resolve()] = (ref.removeprefix('refs/heads/'), values['HEAD'])
    return result


def project_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not re.fullmatch(r'/[\w./-]+', parsed.path)):
        raise RuntimeError('业务项目需要无内嵌凭据的 HTTPS 远端')
    return url.removesuffix('.git')


@dataclass(frozen=True)
class Evidence:
    name: str
    sha: str
    status: str
    target: str = ''
    link: str = ''


@dataclass(frozen=True)
class Delivery:
    """Keep the full merge identity separate from the abbreviated public status."""
    message: str
    merge: str = ''
    sequence: int | None = None
    prefix: str = ''
    suffix: str = ''

    def text(self, accepted=False):
        phase = self.message
        if accepted and self.merge:
            phase = '已验收 · ' + phase.removeprefix('已合并 · ')
        return self.prefix + phase + self.suffix


def delivery(entries, route, show_links=False):
    required = ROUTES.get(route, ())
    missing = set(required) - {e.name for e in entries}
    message = render(entries, show_links, missing)
    if (missing or not entries or (route and not required)
            or not all(e.status == '已合并' and SHA.fullmatch(e.sha) and e.target for e in entries)):
        return Delivery(message)
    proof = sorted((e.name, e.sha, e.target) for e in entries)
    return Delivery(message, hashlib.sha256(json.dumps(proof).encode()).hexdigest())


def render(entries, show_links, missing=()):
    if not entries:
        return ''
    states = {e.status for e in entries}
    if missing and '已合并' in states:
        title = '部分已合并'
    elif len(states) == 1:
        title = entries[0].status
    elif '已合并' in states:
        title = '部分已合并'
    else:
        title = '进度不一致'
    details = []
    for e in entries:
        bits = [LABELS[e.name]]
        if len(states) > 1:
            bits.append(e.status)
        if e.target:
            target = e.target
            match = re.search(r'(\d+\.\d+\.\d+)$', target)
            bits.append(match[1] if match else target)
        bits.append(e.sha[:8])
        details.append(' '.join(bits))
    details.extend(f'{LABELS[name]} 暂无提交证据' for name in sorted(missing))
    links = [e.link for e in entries if show_links and e.link]
    return ' · '.join([title, ' / '.join(details), *links])


class Progress:
    def __init__(self, cfg, repos, options):
        self.cfg, self.repos = cfg, repos
        self.branches = options.get('branches', {})
        self.show_links = options.get('links', False)
        # Directory worktrees and index share refs even when their sparse paths differ.
        self.shared_root = {name for name, spec in COMPONENTS.items() if spec['kind'] == 'directory'}
        if self.shared_root:
            self.shared_root.add('index')
        self.reset()

    def task_branch(self, name, ref, prefix):
        if name in self.shared_root:
            return ref == f'{prefix}-{name}'
        return ref == prefix or ref.startswith(prefix + '-')

    def reset(self):
        # Cache per scan, including failed network calls. No cache across scans.
        self.registry = {}
        self.remotes = {}
        self.integration = {}
        self.contains = lru_cache(maxsize=1024)(self._contains)

    def remote(self, name):
        if name not in self.remotes:
            self.remotes[name] = None
            project = Path(self.cfg['project'])
            repo = project if name == 'index' or name in self.shared_root else project / REPOS[name]
            base = project_url(git(repo, 'remote', 'get-url', 'origin'))
            # The baseline origin may be a local staging repository. Only the
            # business project's remote can establish a push or a remote merge.
            refs = git(repo, 'ls-remote', '--heads', 'origin', f'refs/heads/codex/{PREFIX}-task-*',
                       *('refs/heads/' + b for b in self.branches[name]))
            self.remotes[name] = (repo, base, heads(refs))
        if self.remotes[name] is None:
            raise RuntimeError('本轮远端检查失败')
        return self.remotes[name]

    def _contains(self, name, sha, tip):
        if sha == tip:
            return True
        for repo in (self.repos[name], self.remote(name)[0]):
            answer = git(repo, 'merge-base', '--is-ancestor', sha, tip)
            if answer is not None:
                return answer
        return None

    def staging_merge(self, name, record, prefix, sha):
        """Report a merge in a *local* relay distinctly, including a rebased task branch."""
        if name not in self.integration:
            repo = self.repos[name]
            location = git(repo, 'remote', 'get-url', 'origin')
            path = Path(location)
            if not path.is_absolute() or location.startswith(('//', '\\\\')) or not path.is_dir():
                self.integration[name] = []
            else:
                # A matching record in a merge subject cannot identify which sibling was rebased.
                candidates = {}
                if name not in self.shared_root:
                    candidates = heads(git(repo, 'for-each-ref', '--format=%(objectname)%09%(refname)',
                                           f'refs/heads/codex/{PREFIX}-task-*'))
                available = heads(git(path, 'for-each-ref', '--format=%(objectname)%09%(refname)',
                                      *('refs/heads/' + b for b in self.branches[name])))
                rows = []
                for branch in self.branches[name]:
                    if branch in available:
                        log = git(path, 'log', '--first-parent', '--merges', '-100',
                                  '--format=%H%x09%P%x09%ct%x09%s', available[branch])
                        for line in log.splitlines():
                            merge, parents, when, subject = line.split('\t', 3)
                            rows.append((branch, merge, parents.split()[1:], int(when), subject, candidates))
                self.integration[name] = rows
        for branch, merge, parents, when, subject, candidates in self.integration[name]:
            if sha in parents:
                return branch, merge
            if (not candidates or
                    not re.search(r'(?<![A-Za-z0-9])' + re.escape(record) + r'(?![A-Za-z0-9])', subject, re.I)):
                continue
            if (any(ref.startswith(prefix + '-') and tip in parents for ref, tip in candidates.items())
                    and int(git(self.repos[name], 'show', '-s', '--format=%ct', sha)) <= when):
                return branch, merge
        return None

    def inspect(self, name, folder, record, pin):
        path = folder / name
        if not path.is_dir() or path.is_symlink() or path.resolve().parent != folder.resolve():
            return None
        if name not in self.registry:
            self.registry[name] = worktrees(git(self.repos[name], 'worktree', 'list', '--porcelain', '-z'))
        branch, sha = self.registry[name].get(path.resolve(), ('', ''))
        prefix = f'codex/{PREFIX}-task-' + record.lower()
        if not self.task_branch(name, branch, prefix) or sha == pin:
            return None
        if not git(self.repos[name], 'merge-base', '--is-ancestor', pin, sha):
            return None
        _, base, refs = self.remote(name)
        link = f'{base}/-/commit/{sha}'
        unknown = False
        for target in self.branches[name]:
            if target not in refs:
                continue
            result = self.contains(name, sha, refs[target])
            if result:
                return Evidence(name, sha, '已合并', target, link)
            unknown |= result is None
        relay = self.staging_merge(name, record, prefix, sha)
        if relay:
            branch_name, merge = relay
            if branch_name in refs and self.contains(name, merge, refs[branch_name]):
                return Evidence(name, merge, '已合并', branch_name, f'{base}/-/commit/{merge}')
            return Evidence(name, merge, '本地已合并，远端待核对', branch_name)
        if any(self.contains(name, sha, tip) for ref, tip in refs.items()
               if self.task_branch(name, ref, prefix)):
            return Evidence(name, sha, '已推送，合并待核对' if unknown else '已推送', link=link)
        return Evidence(name, sha, '已提交，远端待核对' if unknown else '本地已提交')

    def describe(self, task, state):
        return self.delivery(task, state).text()

    def delivery(self, task, state):
        return delivery(self.evidence(task, state), task.route, self.show_links)

    def evidence(self, task, state):
        if not self.branches or task.for_check:
            return []
        folder = sessions.destination(task, None)
        if not (folder / 'session.json').is_file():
            return []
        session = sessions.restore(folder)
        publication = json.dumps([task.publisher, task.stamp, task.digest])
        if (session.get('record') != task.id or session.get('source') != task.source
                or session.get('thread') != state['thread'] or session.get('pins') != self.cfg['pins']
                or session.get('publication') != hashlib.sha256(publication.encode()).hexdigest()):
            return []
        entries = []
        for name in LABELS:
            if name in self.branches:
                evidence = self.inspect(name, folder, task.id, self.cfg['pins'][name])
                if evidence:
                    entries.append(evidence)
        return entries
