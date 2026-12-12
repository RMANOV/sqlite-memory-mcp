#!/usr/bin/env python3
"""Rationyx pilot. Run with a trusted CPython 3.12 and -I. No root privileges."""
import argparse
import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
LOCK = HERE / 'locks'
URL = 'https://github.com/RMANOV/sqlite-memory-mcp.git'
PIN = 'f4d306e2bdb03116d98d5dd4f70b1fb035aaceda'
PARENT = '538fb5d356d342a9d9c4bfe5ed0ae02c160c1448'
TREE = 'a193c4d0c7a0cc7cf4af1c2d3e72ed862a9d2198'
KEY = '968479A1AFF927E37D1A566BB5690EEEBB952194'
BASE_EPOCH = '1797080329'
EPOCH = '1797097306'
APPLICATION_TREE = '127c0bffcb238c845269fd8f0a4c0bec129eaadd'
PATCH_SHA256 = 'f42cd0ece089a793fc8cfbac8fb3dfb1aeaa494df276a4b957ad23ef0283c5c6'
KIT_VERSION = '1.1.0'
APP = 'sqlite_memory_mcp-3.14.0-py3-none-any.whl'
APPHASH = '9b1cdb6a2358feb0ec3cfc880cb61235d82f11a60004290b2996a7319f3d0924'
TESTS = ['test_install_demo_flow', 'test_approval_impact',
         'test_pyproject_manifest_completeness', 'test_surface_contract',
         'test_surface_contract_guard','test_backup_generation_collision',
         'test_compressed_backup','test_db_utils_durability','test_memory_backup_cli']
GIT = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'http.followRedirects=false',
       '-c', 'fetch.fsckObjects=true', '-c', 'core.autocrlf=false']
PIP = ['--isolated', '--disable-pip-version-check', '--no-cache-dir']
FLAGS = ['--no-deps', '--no-index', '--only-binary=:all:', '--require-hashes', '--no-compile']


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')


def preflight():
    require(sys.flags.isolated and sys.implementation.name == 'cpython' and
            sys.version_info[:2] == (3, 12), 'Use python3.12 -I pilot.py ...')
    require(sys.platform == 'linux' and platform.machine() == 'x86_64', 'Requires Linux x86_64')
    libc, ver = platform.libc_ver()
    require(libc == 'glibc' and tuple(map(int, ver.split('.')[:2])) >= (2, 34),
            'Requires glibc 2.34 or later')
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE VIRTUAL TABLE probe USING fts5(body)')
    entries = set()
    for line in (HERE / 'SHA256SUMS').read_text().splitlines():
        h, name = line.split('  ', 1)
        require(not Path(name).is_absolute() and '..' not in Path(name).parts and name not in entries,
                'Invalid inventory entry')
        entries.add(name)
        f = HERE / name
        require(f.is_file() and not f.is_symlink() and sha(f) == h, 'Kit mismatch: ' + name)
    files = set()
    def scan_failure(err):
        raise err
    for root, dirs, names in os.walk(HERE, onerror=scan_failure):
        for name in dirs + names:
            require(not (Path(root)/name).is_symlink(), 'Unexpected symlink in kit')
        files.update((Path(root)/name).relative_to(HERE).as_posix() for name in names)
    require(files == entries | {'SHA256SUMS'}, 'Kit inventory mismatch')
    require(sha(HERE/'application.patch') == PATCH_SHA256, 'Unexpected application patch')
    require((LOCK/'application.lock').read_text().splitlines() ==
            ['sqlite-memory-mcp==3.14.0 --hash=sha256:'+APPHASH], 'Application lock mismatch')
    for name in ('git', 'gpg'):
        require(shutil.which(name), 'Missing executable: ' + name)
    manifest = json.loads((LOCK / 'wheels.json').read_text())
    require(len(manifest) == 69 and 'sqlite-memory-mcp' not in manifest, 'Incorrect dependency set')
    expected = {n + '==' + x['version'] + ' --hash=sha256:' + x['sha256'] for n,x in manifest.items()}
    require(expected == set((LOCK/'all.lock').read_text().splitlines()), 'Lock differs from wheel manifest')
    parts = [set((LOCK/(k+'.lock')).read_text().splitlines()) for k in ('build','runtime','bootstrap','test')]
    require(set.union(*parts) == expected, 'Lock coverage mismatch')
    return manifest


def env_for(root, venv=None, online=False):
    home = root / 'home'
    tmp = root / 'tmp'
    for p in (home, tmp, root/'logs', root/'gpg'):
        p.mkdir(mode=0o700, exist_ok=True)
    path = os.pathsep.join(dict.fromkeys(str(Path(shutil.which(x)).parent) for x in ('git','gpg')))
    env = dict(HOME=str(home), TMPDIR=str(tmp), LC_ALL='C.UTF-8', TZ='UTC', PATH=path+':/usr/bin:/bin',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_NO_REPLACE_OBJECTS='1', GNUPGHOME=str(root/'gpg'),
               PYTHONNOUSERSITE='1', PYTHONSAFEPATH='1', PYTHONHASHSEED='0', PIP_CONFIG_FILE=os.devnull,
               PIP_NO_INDEX='1', PIP_DISABLE_PIP_VERSION_CHECK='1', SOURCE_DATE_EPOCH=EPOCH,
               FASTMCP_CHECK_FOR_UPDATES='off', FASTMCP_SHOW_SERVER_BANNER='false',
               FASTMCP_TELEMETRY_MODE='off', SQLITE_MEMORY_DB=str(root/'synthetic.db'),
               SQLITE_MEMORY_LOG_DIR=str(root/'logs'), PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    if venv:
        env['PATH'] = str(venv/'bin') + ':' + env['PATH']
        env['VIRTUAL_ENV'] = str(venv)
    if online:
        for k,v in os.environ.items():
            if k.lower() in ('http_proxy','https_proxy','all_proxy','no_proxy','ssl_cert_file','ssl_cert_dir'):
                env[k] = v
    return env


def run(cmd, cwd, env, timeout=240, stderr=False):
    p = subprocess.run(list(map(str,cmd)), cwd=cwd, env=env, text=True,
                       capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise RuntimeError(f'{Path(cmd[0]).name} exited {p.returncode}\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}')
    return (p.stderr if stderr else p.stdout).strip()


def git_source(root, cache, online):
    repo = root/'repo'
    env = env_for(root, online=online)
    shutil.copyfile(HERE/'github-web-flow.gpg', root/'gpg/pubring.gpg')
    run(GIT+['init','-q','--template=','--object-format=sha1','--initial-branch=work',repo],root,env)
    def git(*args, **kw):
        return run(GIT+list(args),repo,env,**kw)
    bundle = cache/'source.bundle'
    if online:
        git('remote','add','origin',URL)
        require(git('remote','get-url','origin') == URL, 'Unexpected remote URL')
        git('fetch','--no-tags','origin', PIN+':refs/heads/pin')
    else:
        require(bundle.is_file() and not bundle.is_symlink(), 'Missing or unsafe source bundle')
        git('bundle','verify',bundle)
        git('fetch','--no-tags',bundle,'refs/heads/pin:refs/heads/pin')
    require(git('rev-parse','refs/heads/pin') == PIN and git('rev-parse',PIN+'^{tree}') == TREE
            and git('rev-parse',PIN+'^') == PARENT, 'Unexpected commit, tree or parent')
    git('fsck','--strict','--no-dangling')
    for rev in (PIN, PARENT):
        status = git('verify-commit','--raw',rev,stderr=True)
        require('[GNUPG:] VALIDSIG '+KEY+' ' in status and
                not re.search(r'\] (BADSIG|ERRSIG|EXPKEYSIG|REVKEYSIG|EXPSIG) ',status),
                'Expected GitHub web-flow signature missing')
    require(git('diff','--name-only',PARENT,PIN,'--','releases/rationyx-mcp-v1.0.0') == '',
            'Legacy release was changed')
    require(git('show','-s','--format=%ct',PIN) == BASE_EPOCH, 'Incorrect source date')
    if online:
        git('bundle','create',bundle,'refs/heads/pin')
    git('checkout','-q','--detach',PIN)
    require(git('rev-parse','HEAD') == PIN and not git('status','--porcelain','--ignored'),
            'Source checkout mismatch')
    # The GitHub signatures cover the unmodified upstream base and its parent.
    # Reconstruct the reviewed candidate with a separate digest and exact Git tree.
    git('apply', '--index', '--whitespace=error', HERE/'application.patch')
    require(git('write-tree') == APPLICATION_TREE and not git('diff','--name-only'),
            'Candidate tree mismatch')
    require(git('diff','--cached','--name-only').splitlines() ==
            ['CHANGELOG.md','README.md','__init__.py','docs/ops/LOCAL_BACKUP.md','pyproject.toml'],
            'Unexpected patch scope')
    project = tomllib.loads((repo/'pyproject.toml').read_text())['project']
    require(project['name']=='sqlite-memory-mcp' and project['version']=='3.14.0' and (repo/'tools/memory_backup.py').is_file() and
            project['requires-python']=='>=3.11' and
            'def explain_approval_impact(' in (repo/'intel_server.py').read_text(),
            'Project metadata or capability mismatch')
    print('PASS signed upstream base and parent, pinned delta and candidate tree', flush=True)
    return repo


def fetch_wheel(item, dest):
    name, x = item
    url = f"https://pypi.org/pypi/{name}/{x['version']}/json"
    def read(address, host, limit):
        with urllib.request.urlopen(address, timeout=45) as r:
            final = urlsplit(r.geturl())
            require(final.scheme=='https' and final.hostname==host,'Unexpected download host')
            data = r.read(limit+1)
            require(len(data) <= limit, 'Oversize download')
            return data
    for i in range(3):
        try:
            meta = json.loads(read(url,'pypi.org',8_000_000))
            files = [f for f in meta['urls'] if f['filename']==x['file'] and
                     f['packagetype']=='bdist_wheel' and not f['yanked'] and
                     f['digests']['sha256']==x['sha256']]
            require(len(files)==1, 'Missing, yanked or changed wheel: '+name)
            active = [a['id'] for a in meta['vulnerabilities'] if not a.get('withdrawn')]
            require(not active, f'Review advisories for {name}: {active}')
            link = files[0]['url']
            require(link.startswith('https://files.pythonhosted.org/'), 'Unexpected PyPI file URL')
            blob = read(link,'files.pythonhosted.org',32_000_000)
            require(hashlib.sha256(blob).hexdigest()==x['sha256'], 'Bad wheel hash: '+name)
            (dest/x['file']).write_bytes(blob)
            return
        except (OSError, TimeoutError) as exc:
            if i == 2:
                raise RuntimeError('Download failed for '+name) from exc
            time.sleep(i+1)


def check_wheels(cache, manifest):
    d = cache/'wheels'
    require(d.is_dir() and not d.is_symlink(), 'Missing or unsafe wheelhouse')
    require({f.name for f in d.iterdir()} == {x['file'] for x in manifest.values()},
            'Wheelhouse has missing or unexpected files')
    for x in manifest.values():
        p = d/x['file']
        require(p.is_file() and not p.is_symlink() and sha(p)==x['sha256'], 'Bad wheel hash: '+p.name)
    return d


def prepare(cache, manifest):
    cache.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as tmp:
        git_source(Path(tmp), cache, True)
    (cache/'wheels').mkdir()
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda item: fetch_wheel(item, cache/'wheels'), manifest.items()))
    check_wheels(cache,manifest)
    print('PASS prepared signed Git history and 69 verified third-party wheels', flush=True)


def pip(py, args, tmp, env):
    return run([py,'-I','-m','pip',*PIP,*args],tmp,env)


def new_env(target, tmp, wheels, groups):
    env = env_for(tmp)
    run([sys.executable,'-I','-m','venv','--without-pip',target],tmp,env)
    py = target/'bin/python'
    base = next(wheels.glob('pip-*.whl'))
    bootstrap = 'import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module("pip",run_name="__main__")'
    args = [py,'-I','-c',bootstrap,base,*PIP,'install',*FLAGS,'--find-links',wheels]
    for group in groups:
        args.extend(['-r',LOCK/(group+'.lock')])
    run(args,tmp,env)
    pip(py,['check'],tmp,env)
    return py


def install_app(py, dist, tmp):
    env = env_for(tmp)
    require(sha(dist/APP)==APPHASH,'Application wheel hash mismatch')
    pip(py,['install',*FLAGS,'--find-links',dist,'-r',LOCK/'application.lock'],tmp,env)
    pip(py,['check'],tmp,env)


def accept(target):
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        env = env_for(tmp,target/'venv')
        py = target/'venv/bin/python'
        require(sha(target/'dist'/APP)==APPHASH,'Application wheel mismatch')
        pip(py,['check'],tmp,env)
        result = json.loads(run([py,'-I',HERE/'accept.py',target/'dist'/APP],tmp,env))
        print('PASS doctor, demo, v1/v2 backup and restore, Core, Intel and Unified stdio',flush=True)
        return result


def install(cache, target, manifest, tests):
    require(not target.exists() and not target.is_symlink(), 'Target must be new')
    wheels = check_wheels(cache,manifest)
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        repo = git_source(tmp,cache,False)
        env = env_for(tmp)
        src = tmp/'src'
        run(GIT+['checkout-index','-a','--prefix='+str(src)+'/'],repo,env)
        build = new_env(tmp/'builder',tmp,wheels,['build'])
        dist = tmp/'dist'
        pip(build,['wheel','--no-deps','--no-index','--no-build-isolation','-w',dist,src],tmp,env)
        observed = sha(dist/APP)
        require(observed==APPHASH,'Unapproved build SHA-256: '+observed)
        print('PASS rebuilt wheel '+observed,flush=True)
        target.mkdir(mode=0o700)
        (target/'dist').mkdir()
        shutil.copyfile(dist/APP,target/'dist'/APP)
        py = new_env(target/'venv',tmp,wheels,['bootstrap','runtime'])
        install_app(py,target/'dist',tmp)
        result = accept(target)
        runtime = env_for(tmp,target/'venv')
        smoke = run([py,'-I',repo/'scripts/registry_smoke.py'],tmp,runtime,timeout=90)
        require(smoke.startswith('PASS registry_smoke:') and 'tools=9' in smoke, 'Core smoke failed')
        result.update(kit_version=KIT_VERSION,app_version='3.14.0',
                      upstream_commit=PIN,upstream_tree=TREE,upstream_parent=PARENT,
                      patch_sha256=PATCH_SHA256,application_tree=APPLICATION_TREE,
                      verified_github_fingerprint=KEY,
                      app_sha256=APPHASH,registry_smoke=smoke.replace(str(target),'<target>'),
                      pytest='not requested',pip_check='PASS',third_party_wheels_checked=len(manifest))
        if tests:
            test = tmp/'test-env'
            tp = new_env(test,tmp,wheels,['bootstrap','runtime','test'])
            install_app(tp,dist,tmp)
            args = [tp,'-I','-m','pytest','-q','--disable-warnings','--maxfail=1',
                    *['tests/'+n+'.py' for n in TESTS]]
            out = run(args,repo,env_for(tmp,test),timeout=360)
            require(re.search(r'\b130 passed\b',out) and not re.search(r'\d+ (skipped|xfailed|failed|errors?)',out),
                    'Incomplete pytest run: '+out[-500:])
            result['pytest']=out.splitlines()[-1]
            result['pytest_files']=TESTS
            print('PASS '+result['pytest'],flush=True)
        result['status']='PASS'
        dump(target/'receipt.json',result)
        print('PASS receipt '+str(target/'receipt.json'),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action',required=True)
    for action in ('prepare','install','check'):
        p = sub.add_parser(action)
        if action!='check':
            p.add_argument('cache',type=Path)
        if action!='prepare':
            p.add_argument('target',type=Path)
        if action=='install':
            p.add_argument('--tests',action='store_true')
    a = parser.parse_args()
    os.umask(0o022)
    manifest = preflight()
    if a.action=='prepare':
        prepare(a.cache.absolute(),manifest)
    elif a.action=='install':
        install(a.cache.absolute(),a.target.absolute(),manifest,a.tests)
    else:
        print(json.dumps(accept(a.target.absolute()),indent=2))


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        sys.exit('STOP: '+str(exc))
