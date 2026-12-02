#!/usr/bin/env python3
"""Explicit, resumable Chromium control builds. Never invoked by npm test."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[2]
LOCK = REPO / 'chromium/upstream.lock.json'
CONFIG = REPO / 'chromium/gn/control.gnargs'


def fail(message):
    raise RuntimeError(message)


def read_lock():
    return validate_lock(json.loads(LOCK.read_text()))


def validate_lock(lock):
    if not isinstance(lock, dict) or lock.get('schema') != 1:
        fail('Unsupported upstream lock schema')
    expected = {
        'chromium': 'https://chromium.googlesource.com/chromium/src.git',
        'depot_tools': 'https://chromium.googlesource.com/chromium/tools/depot_tools.git',
    }
    for name, url in expected.items():
        if lock[name]['url'] != url or not re.fullmatch(r'[0-9a-f]{40}', lock[name]['revision']):
            fail(f'Invalid official source pin: {name}')
    if not re.fullmatch(r'[0-9a-f]{64}', lock['chromium']['deps_sha256']):
        fail('Invalid DEPS digest')
    return lock


def run(args, cwd, env=None, capture=False, foreground=False):
    if not capture:
        print('+ ' + ' '.join(str(arg) for arg in args), flush=True)
    command = [str(arg) for arg in args]
    if sys.platform == 'win32':
        resolved = shutil.which(command[0], path=(env or os.environ).get('PATH'))
        if resolved:
            command[0] = resolved
    options = {}
    if foreground and sys.platform == 'win32':
        # Hosted services can inherit BELOW_NORMAL priority. Chromium's test
        # launcher requires normal priority and verifies it in every child.
        # Set only this child process, leaving the runner/build priority alone.
        options['creationflags'] = subprocess.NORMAL_PRIORITY_CLASS
    result = subprocess.run(command, cwd=cwd, env=env, **options,
                            check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


# Chromium checkouts hold Git LFS pointer files, never LFS content. A global
# Git configuration that requires the LFS filter would otherwise make every
# status check depend on git-lfs being on PATH, and fail where it is not (a
# runner service's PATH). Without the filter a pointer file hashes as itself.
NO_LFS = ('-c', 'filter.lfs.process=', '-c', 'filter.lfs.clean=',
          '-c', 'filter.lfs.smudge=', '-c', 'filter.lfs.required=false')


def git(directory, *args):
    return run(['git', *NO_LFS, *args], directory, capture=True)


def digest(file):
    value = hashlib.sha256()
    with file.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def runtime_path(name):
    if not isinstance(name, str) or not name or '\0' in name:
        fail('Invalid runtime path')
    portable = name.replace('\\', '/')
    path = PurePosixPath(portable)
    if path.is_absolute() or any(part == '..' or ':' in part for part in path.parts):
        fail('Runtime path escapes its output directory: ' + name)
    result = path.as_posix()
    if result == '.':
        fail('Runtime closure must name specific outputs')
    return result


def runtime_snapshot(output, roots):
    output = output.resolve(strict=True)
    if not isinstance(roots, list) or not roots:
        fail('Runtime closure is empty or malformed')
    roots = sorted({runtime_path(name) for name in roots})
    files, observed, hashes = {}, {}, {}

    def identity(value):
        return (value.st_dev, value.st_ino, value.st_size,
                value.st_mtime_ns, value.st_mode)

    def visit(name):
        name = runtime_path(name)
        if name in files:
            return
        file = output / name
        resolved = file.resolve(strict=True)
        if resolved == output or output not in resolved.parents:
            fail('Runtime dependency resolves outside its output: ' + name)
        before = file.lstat()
        observed[name] = identity(before)
        if file.is_symlink():
            target = os.readlink(file)
            if Path(target).is_absolute() or PurePosixPath(target.replace('\\', '/')).is_absolute() or ':' in target:
                fail('Runtime symlinks must be portable and relative: ' + name)
            files[name] = {'kind': 'symlink', 'target': target.replace('\\', '/')}
            visit(resolved.relative_to(output).as_posix())
        elif file.is_dir():
            children = sorted(child.name for child in file.iterdir())
            files[name] = {'kind': 'directory', 'children': children}
            for child in children:
                visit(name + '/' + child)
        elif file.is_file():
            key = (resolved, identity(before))
            if key not in hashes:
                hashes[key] = digest(file)
            files[name] = {'kind': 'file', 'size': before.st_size,
                           'sha256': hashes[key]}
        else:
            fail('Unsupported runtime file type: ' + name)
        if not file.is_symlink() and resolved.relative_to(output).as_posix() != name:
            canonical = resolved.relative_to(output).as_posix()
            files[name]['resolved'] = canonical
            visit(canonical)
        if os.name != 'nt' and not file.is_symlink():
            files[name]['mode'] = stat.S_IMODE(before.st_mode)

    for name in roots:
        visit(name)
    # Catch concurrent link/resource changes across the entire snapshot.
    for name, before in observed.items():
        if identity((output / name).lstat()) != before:
            fail('Runtime changed while recording: ' + name)
    return {'schema': 1, 'roots': roots,
            'files': dict(sorted(files.items()))}


def verify_runtime(output, manifest):
    if (not isinstance(manifest, dict) or type(manifest.get('schema')) is not int or
            manifest.get('schema') != 1 or
            not isinstance(manifest.get('files'), dict) or not manifest['files']):
        fail('Invalid runtime manifest')
    current = runtime_snapshot(output, manifest.get('roots'))
    if current != manifest:
        fail('Runtime files differ from the successful build manifest')
    return current


def capture_runtime(root, output, label, env, executable):
    graph = json.loads(run(['gn', 'desc', output, '//chrome:chrome',
                            'runtime_deps', '--format=json'], root / 'src', env, capture=True))
    manifest = runtime_snapshot(output, graph['//chrome:chrome']['runtime_deps'])
    main = executable.resolve().relative_to(output.resolve()).as_posix()
    if main not in manifest['files']:
        fail('Runtime closure does not contain the browser executable')
    file = root / 'evidence' / (label + '-runtime-files.json')
    atomic_json(file, manifest)
    return {'file': str(file), 'sha256': digest(file), 'output': str(output.resolve()),
            'entries': len(manifest['files'])}


def require_runtime(metadata, output, executable, record_directory):
    if (not isinstance(metadata, dict) or
            any(not isinstance(metadata.get(key), str) or not metadata[key]
                for key in ('file', 'output', 'sha256')) or
            not re.fullmatch(r'[0-9a-f]{64}', metadata['sha256'])):
        fail('A complete runtime manifest is required')
    if Path(metadata['output']).resolve() != output.resolve():
        fail('Runtime output differs from the build record')
    file = Path(metadata['file']).resolve(strict=True)
    if file.parent != record_directory.resolve(strict=True):
        fail('Runtime manifest is outside its evidence directory')
    if digest(file) != metadata.get('sha256'):
        fail('Runtime manifest digest differs from the build record')
    manifest = verify_runtime(output, json.loads(file.read_text()))
    main = executable.resolve().relative_to(output.resolve()).as_posix()
    if main not in manifest['files']:
        fail('Runtime manifest excludes the browser executable')
    return manifest


def atomic_json(file, value):
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=file.parent, prefix=file.name + '.')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, file)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def engine_root(raw):
    root = Path(raw).expanduser().resolve()
    if root == REPO or REPO in root.parents or root in REPO.parents:
        fail('Use a dedicated external checkout outside the Fly repository')
    if any(char.isspace() for char in str(root)):
        fail('Chromium checkout paths must not contain whitespace')
    root.mkdir(parents=True, exist_ok=True)
    return root


LEASE_TOKEN = 'FLY_ENGINE_LEASE'


@contextlib.contextmanager
def exclusive(root):
    # Atomic mkdir works on the supported build hosts without an extra module.
    lease = root / '.fly-engine-operation'
    # A long operation (engine_update.py) holds the lease for its entire
    # sequence and runs these commands as children; they inherit its token.
    token = os.environ.get(LEASE_TOKEN)
    if token and lease.is_dir():
        try:
            owner = json.loads((lease / 'owner.json').read_text())
        except (OSError, ValueError):
            owner = {}
        if owner.get('token') == token:
            yield
            return
    try:
        lease.mkdir()
    except FileExistsError:
        fail(f'Another engine command owns {lease}; inspect owner.json and its '
             'process before removing a stale lease. Never run sync during a build.')
    try:
        record = {'pid': os.getpid(), 'host': platform.node(), 'command': sys.argv[1:]}
        if token:
            record['token'] = token
        atomic_json(lease / 'owner.json', record)
        yield
    finally:
        (lease / 'owner.json').unlink(missing_ok=True)
        lease.rmdir()


def environment(root):
    env = dict(os.environ)
    env['PATH'] = str(root / 'depot_tools') + os.pathsep + env.get('PATH', '')
    env['DEPOT_TOOLS_UPDATE'] = '0'
    env['DEPOT_TOOLS_METRICS'] = '0'
    env['DEPOT_TOOLS_WIN_TOOLCHAIN'] = '0'
    env['PYTHONUTF8'] = '1'
    # Preserve pinned source bytes on Windows without changing the owner's
    # global Git configuration. Dependencies inherit this runtime-only setting.
    count = int(env.get('GIT_CONFIG_COUNT', '0'))
    env[f'GIT_CONFIG_KEY_{count}'] = 'core.autocrlf'
    env[f'GIT_CONFIG_VALUE_{count}'] = 'false'
    env['GIT_CONFIG_COUNT'] = str(count + 1)
    return env


SISO_LOG_RETENTION_SECONDS = 7 * 24 * 3600


def run_hooks(root, env):
    command = ['gclient', 'runhooks']
    if sys.platform == 'win32':
        run(command, root, env)
        return
    # vpython extracts wheels in the system temp directory. Keep that
    # scratch space on the engine volume, which doctor checks for free space.
    temporary = root / 'tmp'
    temporary.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='hooks-', dir=temporary) as scratch:
        if sys.platform == 'linux' and env.get('RUNNER_ENVIRONMENT') == 'self-hosted':
            # The pinned vpython can strip TMPDIR before invoking uv. Give
            # the hook process tree its own /tmp without changing the host.
            command = ['bwrap', '--bind', '/', '/', '--dev-bind', '/dev', '/dev',
                       '--bind', scratch, '/tmp', '--', *command]
        run(command, root, dict(env, TMPDIR=scratch))


def autoninja(root, arguments, env):
    """Build in root/src with the build's temporary files under the engine root.

    Siso writes its glog logs (around 100 MB per full build) to $TMPDIR and
    never removes them. Where /tmp is a size-limited tmpfs it fills up, and
    Siso aborts the build as soon as it cannot write a log line. Keep them on
    the build's own disk, under root/tmp, and drop the ones older than a week.
    Tests keep the caller's $TMPDIR."""
    env = dict(env if env is not None else os.environ)
    if sys.platform != 'win32':
        temporary = root / 'tmp'
        temporary.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - SISO_LOG_RETENTION_SECONDS
        for log in temporary.glob('siso.*'):
            try:
                if log.is_symlink() or log.stat().st_mtime < cutoff:
                    log.unlink()
            except FileNotFoundError:
                pass
        env['TMPDIR'] = str(temporary)
    run(['autoninja', *arguments], root / 'src', env)


def doctor(root, minimum_free_gib=100):
    for tool in ('git', 'python3'):
        if not shutil.which(tool):
            fail(f'Missing required tool: {tool}')
    free = shutil.disk_usage(root).free
    ram = None
    if sys.platform == 'linux':
        ram = int(re.search(r'MemTotal:\s+(\d+)', Path('/proc/meminfo').read_text())[1]) * 1024
    result = {'platform': platform.platform(), 'machine': platform.machine(),
              'cpus': os.cpu_count(), 'free_bytes': free, 'ram_bytes': ram,
              'root': str(root), 'python': platform.python_version()}
    print(json.dumps(result, indent=2))
    if sys.version_info < (3, 9):
        fail('Chromium requires Python 3.9 or newer')
    if free < minimum_free_gib * 1024**3:
        fail(f'Less than {minimum_free_gib} GiB free: source sync/build requires another volume')
    if ram is not None and ram < 8 * 1024**3:
        fail('Less than 8 GiB RAM: below upstream Linux build minimum')
    return result


def verify_checkout(directory, pin, submodules=True, managed_dependencies=None):
    """`submodules=False` ignores gitlink differences: right after src moves
    to a new pin its dependencies still sit at the old revisions until gclient
    sync moves them, and verify_dependencies checks each one after that."""
    if not (directory / '.git').exists():
        fail(f'Missing Git checkout: {directory}; run bootstrap first')
    if git(directory, 'remote', 'get-url', 'origin') != pin['url']:
        fail(f'Unexpected origin in {directory}; no changes made')
    if git(directory, 'rev-parse', 'HEAD') != pin['revision']:
        fail(f'Unexpected source revision in {directory}; no reset is permitted. '
             'If the Chromium pin moved, update this checkout with '
             'scripts/chromium/engine_update.py upgrade')
    status = ['status', '--porcelain=v2', '-z', '--untracked-files=normal']
    if not submodules:
        status.append('--ignore-submodules=all')
    for entry in git(directory, *status).split('\0'):
        if not entry:
            continue
        fields = entry.split(' ', 8)
        # gclient's inherited DEPS variables can override a nested gitlink.
        # Accept only an unstaged gitlink difference covered by the completed
        # inventory, and verify that checkout's origin, revision and contents.
        if (managed_dependencies and len(fields) == 9 and fields[:2] == ['1', '.M']
                and fields[3:6] == ['160000'] * 3):
            child = directory / fields[8]
            expected = managed_dependencies.get(child)
            if expected:
                verify_checkout(child, expected, managed_dependencies=managed_dependencies)
                continue
        fail(f'Dirty checkout: {directory}; preserve and inspect changes first')


def checkout(root, name, pin):
    directory = root / name
    if directory.exists() and not (directory / '.git').exists() and any(directory.iterdir()):
        fail(f'Refusing to use nonempty non-Git directory: {directory}')
    directory.mkdir(exist_ok=True)
    if not (directory / '.git').exists():
        run(['git', 'init'], directory)
        run(['git', 'remote', 'add', 'origin', pin['url']], directory)
    if git(directory, 'remote', 'get-url', 'origin') != pin['url']:
        fail(f'Unexpected origin: {directory}')
    # A cancelled initial fetch has no HEAD and can safely resume. Existing
    # checkouts at another revision require a deliberate upstream-update review.
    head = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=directory,
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if head.returncode == 0:
        verify_checkout(directory, pin)
        return
    if any(item.name != '.git' for item in directory.iterdir()):
        fail(f'Unborn checkout has unrelated files: {directory}')
    run(['git', 'fetch', '--depth=1', 'origin', pin['revision']], directory)
    run(['git', '-c', 'core.autocrlf=false', 'checkout', '--detach', pin['revision']], directory)
    verify_checkout(directory, pin)


def verify(root, lock, submodules=True):
    verify_checkout(root / 'depot_tools', lock['depot_tools'])
    verify_checkout(root / 'src', lock['chromium'], submodules)
    if digest(root / 'src/DEPS') != lock['chromium']['deps_sha256']:
        fail('DEPS differs from the pinned upstream content')
    return environment(root)


def gclient_config(root, lock):
    expected = ('solutions = [\n  {"name": "src", "url": ' +
                repr(lock['chromium']['url']) +
                ', "managed": False, "custom_deps": {}, "custom_vars": {}},\n]\n')
    file = root / '.gclient'
    if file.exists() and file.read_text() != expected:
        fail('Existing .gclient differs; refusing to overwrite checkout configuration')
    if not file.exists():
        file.write_text(expected)


def verify_dependencies(root, source_verifier=None):
    file = root / 'evidence/dependency-revisions.json'
    record = root / 'evidence/sync.json'
    if not file.exists() or not record.exists():
        fail('No completed dependency inventory; run sync first')
    expected = json.loads(record.read_text())['details']['dependency_revisions_sha256']
    if digest(file) != expected:
        fail('Dependency revision inventory changed since sync')
    dependencies = json.loads(file.read_text())
    managed = {}
    for relative, pin in dependencies.items():
        if pin.get('rev') is None:
            continue
        directory = (root / relative).resolve()
        if root not in directory.parents or ':' in relative or not re.fullmatch('[0-9a-f]{40}', pin['rev']):
            fail('Invalid dependency inventory path or revision')
        managed[directory] = {'url': pin['url'], 'revision': pin['rev']}
    def check(item):
        relative, pin = item
        if pin.get('rev') is None:
            return  # CIPD/GCS objects are content-pinned in DEPS, not Git trees.
        if relative == 'src' and source_verifier is not None:
            source_verifier()
            return
        directory = (root / relative).resolve()
        verify_checkout(directory, managed[directory], managed_dependencies=managed)
    with ThreadPoolExecutor(max_workers=8) as pool:
        # Consume all futures; do not leave background Git operations running.
        results = list(pool.map(check, dependencies.items()))
    print(f'Checked {len(results)} dependency records (Git revisions and clean trees).', flush=True)


def require_stage(root, stage, lock):
    file = root / 'evidence' / (stage + '.json')
    if not file.exists() or json.loads(file.read_text())['lock_sha256'] != digest(LOCK):
        fail(f'{stage} has not succeeded for the current lock; run it first')


def evidence(root, stage, lock, details=None):
    value = {'stage': stage, 'completed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
             'lock_sha256': digest(LOCK), 'source': lock,
             'fly_commit': git(REPO, 'rev-parse', 'HEAD'),
             'fly_dirty': bool(git(REPO, 'status', '--porcelain')),
             'details': details or {}}
    atomic_json(root / 'evidence' / (stage + '.json'), value)


def binary(root):
    output = root / 'src/out/FlyControl'
    if sys.platform == 'darwin':
        return output / 'Chromium.app/Contents/MacOS/Chromium'
    return output / ('chrome.exe' if sys.platform == 'win32' else 'chrome')


def require_control(root, lock, config):
    require_stage(root, 'build', lock)
    details = json.loads((root / 'evidence/build.json').read_text())['details']
    args = root / 'src/out/FlyControl/args.gn'
    expected = digest(config)
    if (details.get('args_sha256') != expected or not args.is_file() or
            digest(args) != expected):
        fail('Control build arguments differ from the requested preset; preserve '
             'the old output and rebuild the source-unmodified control')
    executable = binary(root)
    if not executable.is_file() or digest(executable) != details.get('sha256'):
        fail('Browser executable differs from the successful build record')
    # Historical M0 records predate runtime closure capture. They retain their
    # original limited scope until an unmodified control build is rerun.
    if 'runtime' in details:
        require_runtime(details['runtime'], executable.parent if sys.platform != 'darwin'
                        else root / 'src/out/FlyControl', executable, root / 'evidence')
    return details


def execute(args):
    lock = read_lock()
    root = engine_root(args.root)
    with exclusive(root):
        if args.command == 'doctor':
            doctor(root, args.minimum_free_gib)
            return
        if args.command == 'bootstrap':
            doctor(root, args.minimum_free_gib)
            checkout(root, 'depot_tools', lock['depot_tools'])
            if sys.platform == 'win32':
                # Bootstrap pinned tools directly; update_depot_tools.bat would
                # move the checkout to a floating upstream revision.
                run([root / 'depot_tools/bootstrap/win_tools.bat'], root, environment(root))
                run([root / 'depot_tools/cipd_bin_setup.bat'], root, environment(root))
            else:
                run([root / 'depot_tools/ensure_bootstrap'], root, environment(root))
            verify_checkout(root / 'depot_tools', lock['depot_tools'])
            checkout(root, 'src', lock['chromium'])
            gclient_config(root, lock)
            evidence(root, 'bootstrap', lock)
            return
        env = verify(root, lock)
        if args.command == 'sync':
            if (root / 'evidence/sync.json').exists():
                verify_dependencies(root)
        else:
            require_stage(root, 'sync', lock)
            verify_dependencies(root)
        if args.command == 'sync':
            doctor(root, args.minimum_free_gib)
            gclient_config(root, lock)
            run(['gclient', 'sync', '--nohooks', '--no-history',
                 '--revision', 'src@' + lock['chromium']['revision'],
                 '--jobs', str(args.jobs)], root, env)
            verify(root, lock)
            revisions = root / 'evidence/dependency-revisions.json'
            revisions.parent.mkdir(exist_ok=True)
            run(['gclient', 'revinfo', '--actual', '--output-json', revisions], root, env)
            evidence(root, 'sync', lock, {'dependency_revisions_sha256': digest(revisions)})
            verify_dependencies(root)
        elif args.command == 'hooks':
            require_stage(root, 'sync', lock)
            run_hooks(root, env)
            verify(root, lock)
            evidence(root, 'hooks', lock)
        elif args.command == 'configure':
            require_stage(root, 'hooks', lock)
            output = root / 'src/out/FlyControl'
            output.mkdir(parents=True, exist_ok=True)
            config = output / 'args.gn'
            if config.exists() and config.read_bytes() != CONFIG.read_bytes():
                fail('Existing control args differ; preserve output before reconfiguration')
            config.write_bytes(CONFIG.read_bytes())
            run(['gn', 'gen', 'out/FlyControl'], root / 'src', env)
            evidence(root, 'configure', lock, {'args_sha256': digest(config)})
        elif args.command == 'build':
            doctor(root, args.minimum_free_gib)
            require_stage(root, 'configure', lock)
            if digest(root / 'src/out/FlyControl/args.gn') != digest(CONFIG):
                fail('Control build arguments changed since configuration')
            autoninja(root, ['-C', 'out/FlyControl', '-j', str(args.jobs), 'chrome'], env)
            verify(root, lock)
            evidence(root, 'build', lock, {'binary': str(binary(root)),
                                          'sha256': digest(binary(root)),
                                          'args_sha256': digest(CONFIG),
                                          'runtime': capture_runtime(root, root / 'src/out/FlyControl',
                                                                     'control', env, binary(root))})
        elif args.command == 'run':
            require_control(root, lock, CONFIG)
            if not re.fullmatch(r'https?://[^\s]+|about:blank', args.url):
                fail('Use an HTTP(S) fixture URL or about:blank')
            profiles = root / 'disposable-profiles'
            profiles.mkdir(exist_ok=True, mode=0o700)
            profile = Path(tempfile.mkdtemp(prefix='control-', dir=profiles))
            print(f'Disposable profile retained for inspection: {profile}', flush=True)
            run([binary(root), '--user-data-dir=' + str(profile), '--no-first-run',
                 '--no-default-browser-check', args.url], root / 'src', env)
            evidence(root, 'run', lock, {'profile': str(profile), 'result': 'process exited successfully; manual acceptance still required'})
        elif args.command == 'verify':
            print('Official pinned source and tools match, with clean working trees.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['doctor', 'bootstrap', 'sync', 'hooks',
                                          'configure', 'build', 'run', 'verify'])
    parser.add_argument('--root', required=True, help='dedicated external Chromium checkout root')
    parser.add_argument('--jobs', type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument('--url', default='about:blank')
    parser.add_argument('--minimum-free-gib', type=int, default=100,
                        help='explicit space floor; configuration-only CI uses 40 GiB')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    if args.minimum_free_gib < 40:
        parser.error('--minimum-free-gib must be at least 40')
    try:
        execute(args)
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        print('Chromium: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
