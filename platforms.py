import json
import copy
import hashlib
from agent import remaining
import os
import re
import subprocess
import time
from datetime import datetime
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.parse import urlencode

HOSTS = {'github': 'https://api.github.com', 'gitcode': 'https://api.gitcode.com/api/v5'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Repo:
    def __init__(self, config):
        self.platform = config['platform']
        self.github = self.platform == 'github'
        self.slug = config['repo']
        if not re.fullmatch(r'[\w.-]+/[\w.-]+', self.slug) or set(self.slug.split('/')) & {'.','..'}:
            raise ValueError('仓库格式应为 owner/repo')
        self.key = self.platform + ':' + self.slug
        self.url = HOSTS[self.platform] + '/repos/' + self.slug
        if not isinstance(config['allowed_ids'], list):
            raise ValueError('allowed_ids 必须是用户 ID 数组或 ["*"]')
        self.allowed = set(map(str, config['allowed_ids']))
        if not self.allowed or any(not x or x.startswith('YOUR_') for x in self.allowed):
            raise ValueError('请设置允许触发的用户 ID')
        self.token = os.getenv(self.platform.upper() + '_TOKEN')
        if not self.token:
            if not os.path.exists('/usr/bin/security'):
                raise ValueError('缺少 ' + self.platform.upper() + '_TOKEN')
            result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s',
                                     'review-twin.' + self.platform, '-a', 'review-twin', '-w'],
                                    text=True, capture_output=True)
            self.token = result.stdout.strip()
            if not self.token:
                raise ValueError('缺少 ' + self.platform.upper() + '_TOKEN 或钥匙串凭证')
        self.http = build_opener(NoRedirect())

    def worker_copy(self):
        other = copy.copy(self)
        other.http = build_opener(NoRedirect())
        other.snapshot = {}
        return other

    def api(self, route, body=None, **params):
        url = self.url + route + ('?' + urlencode(params) if params else '')
        data = json.dumps(body).encode() if body is not None else None
        headers = {'Authorization': 'Bearer ' + self.token, 'User-Agent': 'ReviewTwin/1',
                   'Content-Type': 'application/json', 'Accept': 'application/json'}
        with self.http.open(Request(url, data, headers), timeout=remaining(30)) as r:
            return json.load(r)

    def pages(self, route, **params):
        previous = None
        for page in range(1, 1001):
            rows = self.api(route, page=page, per_page=100, **params)
            if not isinstance(rows, list):
                raise ValueError('API 没有返回列表')
            if not rows:
                return
            if rows == previous:
                raise ValueError('分页未推进')
            yield from rows
            if len(rows) < 100:
                return
            previous = rows
        raise RuntimeError('超出分页上限')

    def route(self, number):
        return ('/issues/' if self.github else '/pulls/') + str(int(number)) + '/comments'

    def comments(self, number):
        params = {} if self.github else {'direction':'desc', 'comment_type':'pr_comment'}
        return self.pages(self.route(number), **params)

    def scan(self, since, cursors):
        if self.github:
            for row in self.pages('/issues/comments', since=since, sort='updated', direction='asc'):
                yield int(row['issue_url'].rsplit('/', 1)[-1]), row
        else:
            pulls = list(self.pages('/pulls', state='open'))
            window=cursors.get('window',0)
            offset=cursors.get('rotate',0) % max(1,len(pulls))
            # Revisit even when GitCode keeps both timestamp and note count unchanged.
            cold={p['number'] for p in (pulls+pulls)[offset:offset+4]} if window else set()
            cursors['rotate']=offset+4
            for pr in pulls:
                n = int(pr['number'])
                key = str(n)
                last = cursors.get(key)
                # Recheck unchanged PRs periodically in case counters lag or cancel out.
                meta_key = 'meta:' + key
                meta = cursors.get(meta_key, {})
                stamp = pr.get('updated_at')
                count = pr.get('notes')
                now = int(time.time())
                active=stamp and datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp() >= now-window
                revisit = bool(window and (last or meta) and (active or pr['number'] in cold))
                if stamp and isinstance(count, int):
                    if (not revisit and meta.get('stamp') == stamp and meta.get('count') == count
                            and 0 <= now - meta['checked'] < 1800):
                        continue
                    cursors[meta_key] = dict(stamp=stamp, count=count, checked=now)
                    if not meta and not last and datetime.fromisoformat(stamp.replace('Z','+00:00')) < datetime.fromisoformat(since.replace('Z','+00:00')):
                        continue
                reached=False
                for i, row in enumerate(self.comments(n)):
                    cid = str(row['id'])
                    if i == 0:
                        cursors[key] = cid
                    if cid == last:
                        reached=True
                    if reached and not revisit:
                        break
                    if not last and not revisit and datetime.fromisoformat(row['created_at'].replace('Z', '+00:00')) < datetime.fromisoformat(since.replace('Z', '+00:00')):
                        break
                    yield n, dict(row, _revisit=reached or (revisit and not last), _head=(pr.get('head') or {}).get('sha'),
                                  _base=(pr.get('base') or {}).get('sha'))

                    if revisit and (reached or not last) and i>=99:
                        break

                if revisit and isinstance(count,int) and count>100:
                    cursor='page:'+key
                    page=cursors.get(cursor,2)
                    rows=self.api(self.route(n),direction='desc',comment_type='pr_comment',page=page,per_page=100)
                    cursors[cursor]=page+1 if len(rows)==100 and page<10 else 2
                    for row in rows:
                        yield n,dict(row,_revisit=True,_head=(pr.get('head') or {}).get('sha'),_base=(pr.get('base') or {}).get('sha'))

    def current_comment(self,n,cid):
        return next((r for r in self.comments(n) if str(r['id'])==cid),None)

    def head(self, n):
        pr = self.api('/pulls/%d' % n)
        self.snapshot = {
            'changed_files': pr.get('changed_files',pr.get('changes_count')),
            'merge_base': (pr.get('diff_refs') or {}).get('base_sha'),
            'source_repo': ((pr.get('head') or {}).get('repo') or {}).get('full_name'),
            'base': (pr.get('base') or {}).get('sha'),
            'base_ref': (pr.get('base') or {}).get('ref'),
            'head_ref': (pr.get('head') or {}).get('ref'),
            'description_hash':hashlib.sha256((pr.get('body') or '').encode()).hexdigest(),
            'title': (pr.get('title') or '')[:500], 'body': (pr.get('body') or '')[:6000],
            'mergeable': pr.get('mergeable'), 'ci': pr.get('ci_status')
        }
        if pr['state'] != 'open':
            return None
        return pr['head']['sha']

    def changes(self, n):
        route = '/pulls/%d/files' % n
        rows = self.pages(route) if self.github else self.api(route)
        files, skipped, budget = [], 0, 60000
        for row in rows:
            patch = row.get('patch')
            if isinstance(patch, dict):
                patch = patch.get('diff')
            patch = patch or row.get('diff')
            if (not patch or len(patch) > budget or row.get('too_large') in (1, '1')
                    or row.get('truncated') in (1,'1','true')):
                skipped += 1
                continue
            files.append({'path':row.get('filename') or row.get('new_path'), 'diff':patch})
            budget -= len(patch)
        expected = getattr(self,'snapshot',{}).get('changed_files')
        if str(expected).isdigit():
            skipped = max(skipped, int(expected)-len(files))
        elif expected and str(expected).endswith('+'):
            skipped += 1
        return files, skipped

    def post(self, n, body):
        return self.api(self.route(n), body={'body':body})

    def inline_comments(self,n):
        params = {} if self.github else {'comment_type':'diff_comment','direction':'desc'}
        return self.pages('/pulls/%d/comments' % n,**params)

    def post_inline(self,n,head,path,line,body):
        args = dict(path=path,body=body)
        if self.github:
            args.update(commit_id=head,line=line,side='RIGHT')
        else:
            args.update(position=line,position_type='text')
        return self.api('/pulls/%d/comments' % n,body=args)
