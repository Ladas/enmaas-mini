#!/usr/bin/env python3
"""Install the pinned gateway, MaaS and PriceTag on a fresh RHEL host."""
import argparse
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import ipaddress
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
# Public Go MaaS API, using its explicit Kubernetes-free EnMaaS profile.
# b169f5a includes the EnMaaS bulk-revoke route registered by maas-api #3.
MAAS_COMMIT = 'b169f5a725c30edfb2aafaa289d3621ffaf27345'
# Published image provenance remains separate from the source-build candidate.
# redhat-et/pricetag-metering publishes quay.io/redhat-et/pricetag-metering
# itself; this repository consumes that image and no longer builds or
# publishes a metering image of its own.
METERING_COMMIT = '20fa70499a0b02e49d0d54abae99854c77760e7c'
# The retired Ladas-fork published build: no OIDC handler and no
# MAAS_API_CA_FILE support. Retained only to reject explicit selection.
LEGACY_METERING_COMMIT = 'ce9c6c51b8dff178637003945b517255c54fc853'
# The reviewed metering source revision. It is the same pin as the published
# image, so source mode exercises the MaaS HTTPS contract the default uses.
SOURCE_METERING_COMMIT = '20fa70499a0b02e49d0d54abae99854c77760e7c'
# PriceTag revisions verified to support the private MaaS HTTPS contract
# (MAAS_API_CA_FILE). --maas-tls-bundle is refused for anything else, because
# prepare.py would otherwise emit MAAS_API_URL/MAAS_API_CA_FILE for a build
# that cannot validate the MaaS certificate.
TLS_CAPABLE_METERING_REVISIONS = (METERING_COMMIT, SOURCE_METERING_COMMIT)
# The reviewed source tree for the pinned commit. A branch is accepted only
# when its head is allowlisted and the fetched tree matches this value, so a
# record with an unexpected tree cannot be built as the reviewed source.
TRUSTED_METERING_TREES = {SOURCE_METERING_COMMIT: 'cf51c632f45b4b9db8b68b13e797a8c4f78fa6ca'}
METERING_REPO = 'https://github.com/redhat-et/pricetag-metering.git'
PRAXIS_IMAGE = 'quay.io/redhat-et/praxis-ai@sha256:240bcdaa73f4ca81a670dc0451db3072aa5190eca71f2af13c5ddfb75e49abdc'
PRAXIS_REVISION = '548f61ccef002f275056982d5104dc161e886210'
# Derive the local source-build tag from the pin so a re-pin cannot leave a
# stale label behind (build-metering derives its standalone default the same way).
METERING_IMAGE = 'localhost/pricetag-metering:standalone-' + SOURCE_METERING_COMMIT[:7]
PUBLISHED_MAAS_IMAGE = 'quay.io/redhat-et/enmaas-api@sha256:cadfb155250de3db167888f82eb532122aa7b4e0ad55f9c22a849b61eb295878'
PUBLISHED_METERING_IMAGE = 'quay.io/redhat-et/pricetag-metering@sha256:2b158902213be0350049643d228fe7ca22ad54a9fe85b4aa306b48f642d0dce0'
CACHE = Path('/var/cache/pricetag-installer')
DEPLOY = Path('/etc/praxis-pricetag')
ADMIN = Path('/root/pricetag-admin')
INPUTS = Path('/root/pricetag-provider-inputs')
LOG = None
LOG_PATH = None
STAGE = 'Setup'


def stage(number, title):
    global STAGE
    STAGE = title
    print(f'\n[{number}/6] {title}\n' + '-' * 54, flush=True)


def open_log(directory='/var/log'):
    global LOG, LOG_PATH
    fd, name = tempfile.mkstemp(prefix='praxis-install-', suffix='.log', dir=directory)
    LOG_PATH = Path(name)
    LOG = os.fdopen(fd, 'w', buffering=1)
    print(f'\nDetailed log: {LOG_PATH} (private)\n'
          f'Follow in another SSH session: sudo tail -f {LOG_PATH}', flush=True)


def wait_for(process):
    started = time.monotonic()
    while True:
        try:
            return process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            print(f'  Working... {int(time.monotonic() - started)}s elapsed', flush=True)


def valid_hostname(value):
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return len(value) <= 253 and all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', part)
                                         for part in value.split('.'))


def run(command, capture=False, label=None):
    command = [str(x) for x in command]
    if LOG is not None:
        LOG.write('+ ' + shlex.join(command) + '\n')
        if not capture:
            print('  ' + (label or ('Running ' + Path(command[0]).name)) + '...', flush=True)
            with subprocess.Popen(command, cwd='/tmp', text=True, stdout=LOG, stderr=LOG,
                                  umask=0o022 if command[0] == 'git' else -1) as process:
                code = wait_for(process)
            if code:
                raise subprocess.CalledProcessError(code, command)
            print('  OK', flush=True)
            return None
    result = subprocess.run(command, check=True, cwd='/tmp', text=True,
                            umask=0o022 if command[0] == 'git' else -1,
                            stderr=LOG,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def service_prefix():
    uid = pwd.getpwnam('praxis-svc').pw_uid
    return ['sudo', '-u', 'praxis-svc', 'env', f'XDG_RUNTIME_DIR=/run/user/{uid}',
            f'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus']


def import_image(image, prefix, component="Image"):
    # Stream between stores and check both processes; a failed save must not be
    # hidden by a successful load. Never use the administrator's cwd as praxis-svc.
    print(f'  Importing {component} into praxis-svc...\n    {image}', flush=True)
    source_id = run(['podman', 'image', 'inspect', image, '--format', '{{.Id}}'], True)
    if not re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', source_id):
        raise RuntimeError('source image ID is invalid')
    save = subprocess.Popen(['podman', 'save', image], stdout=subprocess.PIPE, stderr=LOG, cwd='/tmp')
    try:
        with save.stdout:
            loaded = subprocess.run(prefix + ['podman', 'load'], stdin=save.stdout, cwd='/tmp',
                                    stdout=LOG, stderr=LOG)
        saved = save.wait()
        if saved or loaded.returncode:
            raise RuntimeError('image export/import failed; no deployment prepared')
    finally:
        if save.poll() is None:
            save.terminate()
            save.wait()
    image_id = run(prefix + ['podman', 'image', 'inspect', source_id, '--format', '{{.Id}}'], True)
    if re.fullmatch(r'[0-9a-f]{64}', image_id):
        image_id = 'sha256:' + image_id
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('image import did not return an immutable image ID')
    print(f'  OK: {component} imported', flush=True)
    return image_id


def checkout(repository, directory, revision=None):
    if directory.exists():
        # Never discard local changes or silently repurpose a cache checkout.
        if directory.is_symlink() or not (directory / '.git').is_dir():
            raise RuntimeError('invalid source cache: ' + str(directory))
        if run(['git', '-C', directory, 'remote', 'get-url', 'origin'], True) != repository:
            raise RuntimeError('source cache has an unexpected origin')
        if run(['git', '-C', directory, 'status', '--porcelain'], True):
            raise RuntimeError('source cache is dirty; review it before retrying')
    else:
        run(['git', 'clone', repository, directory])
    if revision:
        # Fetch the explicit repository URL rather than a mutable origin
        # configuration, then check out the fetched object.
        run(['git', '-C', directory, 'fetch', repository, revision])
        run(['git', '-C', directory, 'checkout', '--detach', 'FETCH_HEAD'])


def preflight(mode, metering_revision=None, maas_tls_bundle=None, maas_tls_self_signed=False):
    if maas_tls_self_signed and mode != 'mock':
        raise ValueError('--maas-tls-self-signed is only supported with --mode mock')
    if os.geteuid() != 0:
        raise ValueError('run with sudo on the RHEL host')
    if not re.search(r'^ID="?rhel"?$', Path('/etc/os-release').read_text(), re.M):
        raise ValueError('this installer supports RHEL only')
    if mode == 'mock' and not (ROOT / 'tests/common/provider.py').is_file():
        raise ValueError('incomplete checkout: tests/common/provider.py is required for mock mode')
    # The pinned PriceTag revisions include the auth/TLS hardening from
    # pricetag-metering PR #170 and refuse unverified private HTTP MaaS
    # validation, so the verified listener must be configured before any host
    # change rather than failing once the services start. A pre-issued bundle
    # or the generated proof-of-concept bundle both satisfy the requirement.
    if metering_revision in TLS_CAPABLE_METERING_REVISIONS and maas_tls_bundle is None \
            and not maas_tls_self_signed:
        raise ValueError('--maas-tls-bundle is required (or --maas-tls-self-signed with '
                         '--mode mock): this PriceTag revision rejects unverified private '
                         'HTTP MaaS validation')
    for path in (DEPLOY, ADMIN):
        if path.exists() or path.is_symlink():
            raise ValueError(f'{path} already exists; this is a fresh installer, not an upgrade command')
    if INPUTS.exists() or INPUTS.is_symlink():
        raise ValueError('existing provider inputs; use the manual setup steps to resume')
    if CACHE.is_symlink() or (CACHE.exists() and (CACHE.stat().st_uid != 0 or CACHE.stat().st_mode & 0o022)):
        raise ValueError('source cache must be root-owned and not group/world writable')


def valid_branch_name(name):
    """Accept a conservative Git branch name before it becomes a remote ref."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', name):
        return False
    if '..' in name or '//' in name or '@{' in name or name.endswith(('/', '.', '.lock')):
        return False
    return all(part and not part.startswith('.') and not part.endswith('.lock')
               for part in name.split('/'))


def verify_metering_tree(revision):
    """Verify that a fetched source commit carries the reviewed tree."""
    expected = TRUSTED_METERING_TREES.get(revision)
    if expected is None:
        return
    tree = run(['git', '-C', CACHE / 'metering', 'rev-parse', f'{revision}^{{tree}}'], True)
    if tree != expected:
        raise ValueError('Source commit tree does not match the reviewed tree')


def resolve_metering_branch(args):
    """Resolve --metering-branch to its head commit before revision-dependent checks.

    Argument parsing records the reviewed source commit as a placeholder while
    a branch is selected, because the head is only knowable from the remote.
    Resolving it here keeps every revision-dependent decision (the MaaS HTTPS
    requirement and the MAAS_API_CA_FILE allowlist) accurate before any host
    change. The default source build is the reviewed commit; branch selection is
    only accepted when its head is on the verified list.
    """
    if not getattr(args, 'metering_branch', None):
        return
    if not valid_branch_name(args.metering_branch):
        raise ValueError('invalid source branch name')
    ref = 'refs/heads/' + args.metering_branch
    listing = run(['git', 'ls-remote', METERING_REPO, ref], True)
    records = [line.split('\t') for line in listing.splitlines() if line.strip()]
    if len(records) != 1 or len(records[0]) != 2 or records[0][1] != ref \
            or not re.fullmatch(r'[0-9a-f]{40}', records[0][0]):
        raise ValueError(f'metering branch {args.metering_branch} was not found in {METERING_REPO}')
    head = records[0][0]
    args.metering_revision = head
    args.metering_branch_head = head
    if head not in TLS_CAPABLE_METERING_REVISIONS:
        raise ValueError(
            f'metering branch {args.metering_branch} resolved to {head}, which is not verified to '
            'support the private MaaS HTTPS contract (MAAS_API_CA_FILE); pin a verified revision '
            'with --metering-revision instead')


def choice(label, options, default):
    print('\n' + label)
    values = list(options)
    for number, value in enumerate(values, 1):
        print(f'  {number}. {options[value]}' + ('  (default)' if value == default else ''))
    while True:
        value = input(f'Choice [{values.index(default) + 1}]: ').strip().lower() or default
        if value.isdigit() and 1 <= int(value) <= len(values):
            value = values[int(value) - 1]
        if value in options:
            print('Selected: ' + options[value])
            return value
        print('Choose one of: ' + ', '.join(values))


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=('real', 'mock'), default='real',
                   help='real providers (default); use mock for synthetic benchmarks')
    p.add_argument('--mock-profiles', action='store_true', help='mock the standard openai/external profiles for later real-provider replacement')
    p.add_argument('--demo-fixture', action='store_true', help='mock mode only: two model aliases for the UI demo')
    p.add_argument('--hostname', help='public IPv4 or DNS name; no scheme, path or port')
    p.add_argument('--provider', action='append', choices=('openai', 'external', 'pricetag'), default=[],
                   help='real mode requires one or more providers; pricetag is the legacy external profile')
    p.add_argument('--openai-key-file', type=Path)
    p.add_argument('--external-key-file', type=Path)
    p.add_argument('--external-api', choices=('openai', 'anthropic', 'both'),
                   help='external endpoint protocol(s): OpenAI-compatible, Anthropic Messages or both')
    p.add_argument('--external-messages-url')
    p.add_argument('--external-openai-url')
    p.add_argument('--external-messages-auth', choices=('x-api-key', 'bearer'), default='x-api-key')
    p.add_argument('--pricetag-key-file', type=Path, help=argparse.SUPPRESS)
    p.add_argument('--pricetag-messages-url', help=argparse.SUPPRESS)
    p.add_argument('--pricetag-openai-url', help=argparse.SUPPRESS)
    p.add_argument('--monthly-usd', type=int, default=5, help='default per-user monthly USD allowance; default 5')
    p.add_argument('--tls-bundle', type=Path, help='pre-issued server.pem, server.key and ca.pem for Praxis ingress')
    p.add_argument('--maas-tls-bundle', type=Path, help='pre-issued server.pem, server.key and ca.pem for the internal MaaS service')
    p.add_argument('--maas-tls-self-signed', action='store_true',
                   help='generate a self-signed internal MaaS TLS bundle during installation (proof of concept)')
    p.add_argument('--oidc-config', type=Path, help='private JSON file for external OIDC login')
    p.add_argument('--maas-database-url-file', type=Path,
                   help='private URL file for the existing external maas database')
    p.add_argument('--metering-database-url-file', type=Path,
                   help='private URL file for the existing external metering database')
    p.add_argument('--external-database-ca-file', type=Path,
                   help='CA certificate required for sslmode=verify-full')
    p.add_argument('--sample-users', action=argparse.BooleanOptionalAction, default=None,
                   help='create Alice and Bob in addition to the required administrator')
    p.add_argument('--yes', action='store_true', help='skip final confirmation, not missing setup prompts')
    p.add_argument('--non-interactive', action='store_true',
                   help='never prompt; require complete options and protected credential files')
    p.add_argument('--plan', action='store_true', help='print stages without credentials, discovery or host changes')
    p.add_argument('--image-mode', choices=('source', 'published'),
                   help='metering source build or digest-pinned published images; MaaS is always published')
    p.add_argument('--praxis-image', help='Praxis image with @sha256 digest; requires --praxis-revision')
    p.add_argument('--praxis-revision', help='expected full Git SHA in the selected Praxis image label')
    p.add_argument('--maas-image', help='published Go maas-api MaaS image, including @sha256 digest')
    p.add_argument('--metering-image', help='published PriceTag image, including @sha256 digest')
    p.add_argument('--maas-revision',
                   help='full maas-api source SHA expected in the published MaaS image label')
    metering_source = p.add_mutually_exclusive_group()
    metering_source.add_argument('--metering-revision', help='full PriceTag source SHA to build or verify')
    metering_source.add_argument('--metering-branch', help='source mode: branch in the PriceTag source repository')
    args = p.parse_args(argv)
    if (args.praxis_image is None) != (args.praxis_revision is None):
        p.error('provide both --praxis-image and --praxis-revision')
    if args.praxis_image is None:
        args.praxis_image, args.praxis_revision = PRAXIS_IMAGE, PRAXIS_REVISION
    if not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[0-9a-f]{64}', args.praxis_image):
        p.error('--praxis-image must include a registry/repository and sha256 digest')
    if not re.fullmatch(r'[0-9a-f]{40}', args.praxis_revision):
        p.error('--praxis-revision must be a full lowercase Git commit SHA')
    interactive = sys.stdin.isatty() and not args.plan and not args.non_interactive
    if args.non_interactive and not args.plan and not args.yes:
        p.error('--non-interactive requires --yes')
    if not args.hostname and interactive:
        args.hostname = input('Gateway public IPv4 or DNS name: ').strip()
    if not args.hostname or not valid_hostname(args.hostname):
        p.error('provide --hostname with a valid IPv4 or DNS name')
    if not 1 <= args.monthly_usd <= 10000:
        p.error('--monthly-usd must be 1–10000')
    if args.maas_tls_self_signed and args.mode != 'mock':
        p.error('--maas-tls-self-signed is only supported with --mode mock (proof-of-concept)')
    if args.maas_database_url_file is not None or args.metering_database_url_file is not None:
        if args.maas_database_url_file is None or args.metering_database_url_file is None:
            p.error('external databases require both --maas-database-url-file and --metering-database-url-file')
        if not args.maas_database_url_file.is_absolute() or not args.metering_database_url_file.is_absolute():
            p.error('external database URL file paths must be absolute')
        if args.external_database_ca_file is not None and not args.external_database_ca_file.is_absolute():
            p.error('external database CA file path must be absolute')
    elif args.external_database_ca_file is not None:
        p.error('--external-database-ca-file requires both external database URL files')
    if args.mode == 'real' and not args.provider:
        if interactive:
            selected = choice('At least one provider is required:', {
                'openai': 'OpenAI directly',
                'external': 'External API provider',
                'both': 'OpenAI directly + external API provider'}, 'both')
            args.provider = ['openai', 'external'] if selected == 'both' else [selected]
        else:
            p.error('real mode requires --provider openai and/or --provider external')
    if args.mock_profiles and (args.mode != 'mock' or args.demo_fixture):
        p.error('--mock-profiles requires --mode mock without --demo-fixture')
    if args.demo_fixture and args.mode != 'mock':
        p.error('--demo-fixture requires --mode mock')
    if args.mode == 'mock' and args.provider:
        p.error('mock mode cannot configure real providers')
    if 'external' in args.provider and not args.external_api:
        if interactive:
            args.external_api = choice('External provider APIs:', {
                'openai': 'OpenAI-compatible (Chat/Responses)',
                'anthropic': 'Anthropic Messages', 'both': 'Both APIs'}, 'both')
        elif args.plan:
            args.external_api = 'both'
        else:
            p.error('--provider external requires --external-api openai|anthropic|both')
    if args.external_api == 'openai' and args.external_messages_url:
        p.error('Messages URL requires --external-api anthropic or both')
    if args.external_api == 'anthropic' and args.external_openai_url:
        p.error('OpenAI URL requires --external-api openai or both')
    for provider in ('openai', 'external', 'pricetag'):
        key_file = getattr(args, provider + '_key_file')
        if key_file and not key_file.is_absolute():
            p.error('credential file paths must be absolute')
        if key_file and provider not in args.provider:
            p.error('--' + provider + '-key-file requires that provider')
    for provider in ('external', 'pricetag'):
        if any(getattr(args, provider + '_' + field) for field in ('messages_url', 'openai_url')) and provider not in args.provider:
            p.error(provider + ' URLs require --provider ' + provider)
    if args.external_api and 'external' not in args.provider:
        p.error('--external-api requires --provider external')
    if args.pricetag_key_file and not (args.pricetag_messages_url or args.pricetag_openai_url):
        p.error('--pricetag-key-file requires a PriceTag URL')
    if not args.plan and (args.non_interactive or not sys.stdin.isatty()) and args.mode == 'real':
        if not args.yes:
            p.error('noninteractive installation requires --yes')
        if any(not getattr(args, provider + '_key_file') for provider in args.provider):
            p.error('noninteractive real installation requires a private key file for each provider')
        if 'external' in args.provider:
            required = ['openai', 'messages'] if args.external_api == 'both' else [
                'messages' if args.external_api == 'anthropic' else 'openai']
            if any(not getattr(args, 'external_' + api + '_url') for api in required):
                p.error('supply an endpoint for each selected external API')
    if args.sample_users is None:
        args.sample_users = True
        if interactive and not args.yes:
            args.sample_users = choice('Initial users:', {
                'yes': 'Admin + sample users Alice and Bob',
                'no': 'Admin only; add users later'}, 'yes') == 'yes'
    if not args.image_mode:
        if args.maas_image or args.metering_image:
            args.image_mode = 'published'
        elif interactive and not args.yes:
            args.image_mode = choice('Application images:', {
                'published': 'Use tested published images (recommended)',
                'source': 'Build the reviewed PriceTag source (compile on RHEL)'}, 'published')
        else:
            args.image_mode = 'published'
    for component in ('maas', 'metering'):
        # MaaS is always the published Go maas-api image; source mode only
        # selects the metering build.
        image = getattr(args, component + '_image')
        if args.image_mode == 'source' and component == 'metering':
            if image:
                p.error('--metering-image requires --image-mode published')
        else:
            if not image:
                image = PUBLISHED_MAAS_IMAGE if component == 'maas' else PUBLISHED_METERING_IMAGE
                setattr(args, component + '_image', image)
            if not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[0-9a-f]{64}', image):
                p.error('--' + component + '-image must include a registry/repository and sha256 digest')
        revision = getattr(args, component + '_revision')
        branch = getattr(args, 'metering_branch', None) if component == 'metering' else None
        if branch:
            if args.image_mode != 'source':
                p.error('branch selection requires --image-mode source')
            if not valid_branch_name(branch):
                p.error('invalid source branch name')
        if not revision:
            expected = MAAS_COMMIT if component == 'maas' else (
                SOURCE_METERING_COMMIT if args.image_mode == 'source' else METERING_COMMIT)
            setattr(args, component + '_revision', expected)
        if not re.fullmatch(r'[0-9a-f]{40}', getattr(args, component + '_revision')):
            p.error('--' + component + '-revision must be a full lowercase Git commit SHA')
    if (not args.metering_branch and args.maas_tls_bundle
            and args.metering_revision not in TLS_CAPABLE_METERING_REVISIONS):
        p.error('--maas-tls-bundle requires a PriceTag revision that supports MAAS_API_CA_FILE')
    if args.maas_tls_bundle and args.maas_tls_self_signed:
        p.error('--maas-tls-bundle and --maas-tls-self-signed are mutually exclusive')
    if (not args.metering_branch and args.maas_tls_self_signed
            and args.metering_revision not in TLS_CAPABLE_METERING_REVISIONS):
        p.error('--maas-tls-self-signed requires a PriceTag revision that supports MAAS_API_CA_FILE')
    args.provider = list(dict.fromkeys(args.provider))
    return args


def provider_module():
    sys.path.insert(0, str(ROOT / 'scripts/common'))
    loader = importlib.machinery.SourceFileLoader('installer_providers', str(ROOT / 'scripts/pricetag/providers'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    module.STATE = INPUTS
    return module


def collect_providers(args, helper):
    """Collect and validate every provider before any installation work."""
    collected = []
    for name in args.provider:
        overrides, apis = {}, None
        if name != 'openai':
            overrides = {'openai': getattr(args, name + '_openai_url'),
                         'anthropic': getattr(args, name + '_messages_url')}
        if name == 'external':
            apis = ['openai', 'anthropic'] if args.external_api == 'both' else [args.external_api]
        helper.MESSAGES_AUTH = args.external_messages_auth if name == 'external' else 'x-api-key'
        urls = helper.provider_urls(name, overrides, apis)
        key = helper.collect_credential(name, urls, getattr(args, name + '_key_file'))
        settings = helper.provider_settings(name, 'openai' if name == 'openai' else 'both',
                    next(iter(urls.values())), key, urls=urls, allocate_secret=False)
        collected.append((name, settings, key))
    return collected


def acquire_images(args, arch):
    stage(3, 'Acquire application images')
    # MaaS is always the published Go maas-api image; source mode only builds
    # the metering component from its reviewed source line.
    print('  MaaS image: ' + args.maas_image, flush=True)
    run(['podman', 'pull', args.maas_image], label='Pulling MaaS')
    if args.image_mode == 'source':
        print('  Resolving metering source and building; this can take several minutes.', flush=True)
        CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        branch = args.metering_branch
        revision = args.metering_revision
        if branch:
            # ls-remote resolved this to a full commit before any host change.
            # Fetch that immutable object, never the moving ref, and require the
            # checked-out HEAD to match it before building.
            resolved_head = getattr(args, 'metering_branch_head', None)
            if not re.fullmatch(r'[0-9a-f]{40}', resolved_head or ''):
                raise ValueError('metering branch was not resolved before image acquisition')
            checkout(METERING_REPO, CACHE / 'metering', resolved_head)
            fetched = run(['git', '-C', CACHE / 'metering', 'rev-parse', 'FETCH_HEAD'], True)
            revision = run(['git', '-C', CACHE / 'metering', 'rev-parse', 'HEAD'], True)
            if not re.fullmatch(r'[0-9a-f]{40}', revision):
                raise ValueError('Source branch did not resolve to a full commit')
            if fetched != resolved_head or revision != resolved_head:
                raise ValueError('Source branch head changed after preflight; retry the install')
            verify_metering_tree(resolved_head)
            args.metering_revision = revision
            # A resolved branch head is not known at parse time; re-check it
            # against the MaaS HTTPS contract before handing it the bundle.
            if ((args.maas_tls_bundle or args.maas_tls_self_signed)
                    and args.metering_revision not in TLS_CAPABLE_METERING_REVISIONS):
                raise ValueError('MaaS TLS requires a PriceTag revision that supports MAAS_API_CA_FILE')
        else:
            checkout(METERING_REPO, CACHE / 'metering', revision)
            verify_metering_tree(revision)
        print(f'  metering: {branch or "commit"} -> {revision}', flush=True)
        run([sys.executable, ROOT / 'scripts/pricetag/build-metering', '--source', CACHE / 'metering',
             '--revision', args.metering_revision, '--tag', METERING_IMAGE,
             '--platform', 'linux/' + arch], label='Building PriceTag')
        images = (args.maas_image, METERING_IMAGE)
    else:
        print('  PriceTag metering image: ' + args.metering_image, flush=True)
        run(['podman', 'pull', args.metering_image], label='Pulling PriceTag metering')
        images = (args.maas_image, args.metering_image)
    print('  Praxis image: ' + args.praxis_image, flush=True)
    run(['podman', 'pull', args.praxis_image], label='Pulling Praxis')
    for image, expected in zip((args.praxis_image, *images),
                               (args.praxis_revision, args.maas_revision, args.metering_revision)):
        revision = run(['podman', 'image', 'inspect', image, '--format',
                        '{{index .Labels "org.opencontainers.image.revision"}}'], True)
        if revision != expected:
            raise ValueError('Image source revision does not match expected commit: ' + image)
        actual_arch = run(['podman', 'image', 'inspect', image, '--format', '{{.Architecture}}'], True)
        if actual_arch != arch:
            raise ValueError('Image architecture does not match this host: ' + image)
        if image == args.maas_image:
            # The Go service embeds its migrations and applies them at startup.
            # Check its binary/layout without network access or credentials.
            layout = run(['podman', 'image', 'inspect', image, '--format',
                          '{{.Config.WorkingDir}}|{{.Config.Entrypoint}}'], True)
            workdir, _, entrypoint = layout.partition('|')
            if workdir != '/app' or entrypoint not in ('', '[]'):
                raise ValueError('MaaS image lacks the documented Go layout (/app, no entrypoint): ' + image)
            run(['podman', 'run', '--rm', '--pull=never', '--read-only', '--cap-drop', 'all',
                 '--security-opt', 'no-new-privileges', '--network', 'none',
                 '--user', '1001:1001', image, '/app/maas-api', '--help'],
                label='Verifying MaaS binary')
    return images


def validate_private_bundle(bundle):
    """Require the generated bundle to stay root-owned and inaccessible to others."""
    info = bundle.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ValueError('generated MaaS TLS bundle is not a private root-owned directory')
    for path in (bundle / 'server.key', bundle / 'server.pem', bundle / 'ca.pem'):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'generated MaaS TLS bundle is not a regular file: {path}')
        if info.st_uid != 0:
            raise ValueError(f'generated MaaS TLS bundle is not root-owned: {path}')
        if info.st_mode & 0o077:
            raise ValueError(f'generated MaaS TLS bundle is not private: {path}')


def remove_deployed_maas_bundle():
    """Remove a copied generated bundle when installation fails."""
    from maas_transport import CA_DIR, TLS_DIR
    for path in (DEPLOY / TLS_DIR / 'server.pem', DEPLOY / TLS_DIR / 'server.key',
                 DEPLOY / CA_DIR / 'ca.pem'):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            print(f'warning: could not remove generated MaaS TLS file {path}: {error}', file=sys.stderr)
    for directory in (DEPLOY / TLS_DIR, DEPLOY / CA_DIR):
        try:
            directory.rmdir()
        except OSError:
            pass


def validate_deployed_maas_bundle(bundle):
    """Confirm prepare.py copied the generated bundle unchanged and safely."""
    from maas_transport import CA_DIR, TLS_DIR
    deployed = ((bundle / 'server.pem', DEPLOY / TLS_DIR / 'server.pem'),
                (bundle / 'server.key', DEPLOY / TLS_DIR / 'server.key'),
                (bundle / 'ca.pem', DEPLOY / CA_DIR / 'ca.pem'))
    for source, path in deployed:
        try:
            info = path.lstat()
        except OSError:
            raise RuntimeError(
                f'prepare.py did not install the generated MaaS TLS bundle: {path}') from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
            raise RuntimeError(
                f'generated MaaS TLS deployment is not a root-owned regular file: {path}')
        if info.st_mode & 0o077:
            raise RuntimeError(
                f'generated MaaS TLS deployment has unsafe permissions: {path}')
        if source.read_bytes() != path.read_bytes():
            raise RuntimeError(
                f'prepare.py changed the generated MaaS TLS bundle: {path}')


@contextlib.contextmanager
def generated_maas_bundle():
    """Create and validate a self-signed MaaS bundle; remove staging and roll back failures."""
    from maas_transport import MAAS_TLS_NAMES
    from tls_bundle import validate_maas_bundle
    # /run is a root-owned, non-persistent directory on the target host. The
    # bundle contains a private key and only has to survive until prepare.py
    # copies it into the protected deployment directory. validate_maas_bundle
    # handshakes every name in MAAS_TLS_NAMES, so a missing SAN fails before
    # installation rather than at runtime.
    try:
        staging = Path(tempfile.mkdtemp(prefix='pricetag-maas-tls-', dir='/run'))
    except OSError as error:
        raise ValueError(f'could not create MaaS TLS staging directory under /run: {error}') from error
    failure = None
    interrupted = False
    try:
        info = staging.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError('generated MaaS TLS staging directory is not root-owned and private')
        bundle = staging / 'maas-tls'
        alt_names = [item for name in MAAS_TLS_NAMES[1:]
                     for item in ('--alt-hostname', name)]
        run([ROOT / 'scripts/remote-gateway/credentials', 'lab-tls', '--directory', bundle,
             '--hostname', MAAS_TLS_NAMES[0], *alt_names],
            label='Generating self-signed MaaS TLS bundle')
        legacy_key = bundle / 'server-key.pem'
        canonical_key = bundle / 'server.key'
        if legacy_key.exists():
            legacy_key.rename(canonical_key)
        elif not canonical_key.exists():
            raise ValueError('credentials lab-tls did not produce a MaaS server key')
        for name in MAAS_TLS_NAMES:
            validate_maas_bundle(bundle, name)
        validate_private_bundle(bundle)
        yield bundle
    except Exception as error:
        failure = error
        remove_deployed_maas_bundle()
        raise
    except BaseException:
        interrupted = True
        remove_deployed_maas_bundle()
        raise
    finally:
        try:
            shutil.rmtree(staging)
        except OSError as error:
            if failure is None and not interrupted:
                raise RuntimeError(
                    f'could not remove generated MaaS TLS staging directory: {staging}') from error
            print(f'warning: could not remove generated MaaS TLS staging directory: {staging}',
                  file=sys.stderr)


def install(args):
    sys.path.insert(0, str(ROOT / 'scripts/pricetag'))
    from prepare import POSTGRES, validate_external_database_urls
    apis = {'openai': 'OpenAI-compatible', 'anthropic': 'Anthropic Messages',
            'both': 'OpenAI-compatible + Anthropic Messages'}
    providers = {'openai': 'OpenAI', 'external': 'External (' + apis.get(args.external_api, 'both APIs') + ')',
                 'pricetag': 'External (legacy PriceTag profile)'}
    print('\nRemote gateway with PriceTag\n' + '=' * 54)
    print(f'  Gateway    https://{args.hostname}:8443')
    print('  Providers  ' + ('OpenAI (mock), External OpenAI/Messages (mock)' if args.mock_profiles else 'Mock providers (benchmark)' if args.mode == 'mock' else
                            ', '.join(providers[name] for name in args.provider)))
    print(f'  Images     {args.image_mode}')
    print('  Praxis     ' + args.praxis_image)
    print('  PostgreSQL ' + ('external (pre-provisioned)' if args.maas_database_url_file else POSTGRES))
    print('  MaaS       ' + args.maas_image)
    print('  PriceTag   ' + (METERING_IMAGE if args.image_mode == 'source' else args.metering_image))
    if args.image_mode == 'source':
        print('  PriceTag ref ' + (args.metering_branch or args.metering_revision))
    if args.maas_tls_self_signed:
        print('  MaaS TLS   self-signed (generated at install)')
    elif args.maas_tls_bundle:
        print('  MaaS TLS   ' + str(args.maas_tls_bundle))
    print('  Users      ' + ('admin, alice, bob' if args.sample_users else 'admin only'))
    print(f'  Budget     ${args.monthly_usd}/month per ordinary user')
    print('\n  1. Validate provider setup   4. Import images')
    print('  2. Prepare RHEL             5. Configure gateway')
    print('  3. Build/pull images        6. Start and verify services')
    if args.plan:
        print('Expected MaaS commit: ' + args.maas_revision)
        if not args.metering_branch:
            print('Expected PriceTag commit: ' + args.metering_revision)
        return
    if args.maas_database_url_file is not None:
        try:
            validate_external_database_urls(args.maas_database_url_file.read_text(),
                                            args.metering_database_url_file.read_text(),
                                            args.external_database_ca_file)
        except (OSError, ValueError) as error:
            raise ValueError(str(error)) from None
    if args.oidc_config is not None:
        if args.metering_revision == LEGACY_METERING_COMMIT:
            raise ValueError('This metering revision has no OIDC handler; select the tested source-build candidate')
        from oidc_config import load as load_oidc
        load_oidc(args.oidc_config, f'https://{args.hostname}:8443')
    if args.tls_bundle or (args.maas_tls_bundle and not args.maas_tls_self_signed):
        from tls_bundle import validate as validate_tls_bundle
        from tls_bundle import validate_maas_bundle
        from maas_transport import MAAS_HOST
        if args.tls_bundle:
            validate_tls_bundle(args.tls_bundle, args.hostname)
        if args.maas_tls_bundle and not args.maas_tls_self_signed:
            validate_maas_bundle(args.maas_tls_bundle, MAAS_HOST)
    preflight(args.mode, args.metering_revision, args.maas_tls_bundle, args.maas_tls_self_signed)
    helper = provider_module()
    stage(1, 'Validate provider setup')
    prepared = collect_providers(args, helper)
    print('\nSetup validated. Ready to install the configuration above.')
    if not args.yes and input('Install on this host? Type install: ').strip() != 'install':
        raise ValueError('installation cancelled')
    if args.maas_tls_self_signed:
        with generated_maas_bundle() as bundle:
            preflight(args.mode, args.metering_revision, bundle, True)
            return _install_host(args, helper, prepared, bundle)
    return _install_host(args, helper, prepared)


def _install_host(args, helper, prepared, generated_bundle=None):
    maas_tls_bundle = generated_bundle if generated_bundle is not None else args.maas_tls_bundle
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    if not arch:
        raise ValueError('supported architectures are x86_64 and aarch64')
    os.umask(0o077)
    open_log()
    stage(2, 'Prepare RHEL')
    run(['dnf', 'install', '-y', 'podman', 'git', 'python3', 'python3-pyyaml', 'openssl',
         'curl', 'sudo', 'policycoreutils-python-utils', 'shadow-utils'])
    run([ROOT / 'scripts/common/install', '--prepare'])
    prefix = service_prefix()
    # Refuse retained data or Quadlets even if someone removed the config directory.
    if (args.maas_database_url_file is None and subprocess.run(
            prefix + ['podman', 'volume', 'exists', 'pricetag-data'], cwd='/tmp').returncode != 1):
        raise ValueError('existing data volume or storage error; review the host instead of reinstalling')
    uid = pwd.getpwnam('praxis-svc').pw_uid
    units = Path(f'/etc/containers/systemd/users/{uid}')
    if list(units.glob('pricetag*')):
        raise ValueError('existing PriceTag Quadlets; review the host instead of reinstalling')
    application_images = acquire_images(args, arch)
    stage(4, 'Import images into the service account')
    ids = [import_image(image, prefix, component) for component, image in
           zip(('Praxis', 'MaaS', 'PriceTag metering'), (args.praxis_image, *application_images))]
    stage(5, 'Configure providers, TLS and budgets')
    for name, settings, key in prepared:
        helper.save_provider(name, settings, key)
    prepared.clear()
    if args.mock_profiles:
        from mock_profiles import save_inputs
        save_inputs(helper)
    command = [sys.executable, ROOT / 'scripts/pricetag/prepare.py', '--hostname', args.hostname,
               '--praxis-image', ids[0], '--maas-image', ids[1], '--metering-image', ids[2],
               '--monthly-usd', str(args.monthly_usd)]
    if args.maas_database_url_file is not None:
        command += ['--maas-database-url-file', args.maas_database_url_file,
                    '--metering-database-url-file', args.metering_database_url_file]
        if args.external_database_ca_file is not None:
            command += ['--external-database-ca-file', args.external_database_ca_file]
    if args.oidc_config is not None:
        command += ['--oidc-config', args.oidc_config]
    if args.tls_bundle is not None:
        command += ['--tls-bundle', args.tls_bundle]
    if maas_tls_bundle is not None:
        command += ['--maas-tls-bundle', maas_tls_bundle]
    if not args.sample_users:
        command += ['--no-sample-users']
    if args.mode == 'mock':
        command += ['--mock-provider']
        if args.mock_profiles:
            command += ['--mock-profiles', '--provider-unit', INPUTS / 'provider-secrets.container',
                        '--price-sources', INPUTS / 'prices.json']
        else:
            command += ['--price-sources', ROOT / 'configs/pricetag/perf-price-sources.json']
        if args.demo_fixture:
            subprocess.run([*prefix, 'podman', 'secret', 'create', 'pricetag-mock-ui-v1', '-'],
                           input=b'synthetic-anthropic', check=True, stdout=subprocess.DEVNULL, cwd='/tmp')
            command += ['--managed-mock', '--mock-secret', 'pricetag-mock-ui-v1']
    else:
        run([sys.executable, ROOT / 'scripts/pricetag/providers', 'export'])
        for option, filename in (('--providers', 'providers.json'), ('--models', 'models.json'),
                                 ('--provider-unit', 'provider-secrets.container'), ('--price-sources', 'prices.json')):
            command += [option, INPUTS / filename]
    run(command, label='Preparing configuration')
    if generated_bundle is not None:
        validate_deployed_maas_bundle(generated_bundle)
    stage(6, 'Start services and verify HTTPS')
    # start runs maas-ready.py, which makes a real HTTPS request through the
    # deployed MaaS CA, so the mounted certificate/key/CA are exercised.
    run([ROOT / 'scripts/pricetag/start'], label='Starting PostgreSQL, MaaS, PriceTag and Praxis')
    run(['curl', '--noproxy', '*', '--fail', '--silent', '--show-error', '--cacert',
         DEPLOY / 'ca.pem', 'https://localhost:8443/login', '--output', '/dev/null'])
    print('\nInstallation complete\n' + '=' * 54)
    print('Dashboard: https://' + args.hostname + ':8443/login')
    print('CA: /etc/praxis-pricetag/ca.pem')
    print('Keys: /root/pricetag-admin/' + ('{admin,alice,bob}.key' if args.sample_users else 'admin.key'))
    if not args.sample_users:
        print('Create an inference user next: docs/quickstarts/remote-gateway-pricetag/users.md')
    print('\nNext: open the dashboard, then connect OpenCode (quickstart steps 4–6).')
    print('Guide: docs/quickstarts/remote-gateway-pricetag/README.md')
    if args.mode == 'mock' and not args.mock_profiles:
        print('Benchmark: sudo python3 scripts/pricetag/benchmark')


def main():
    args = parse_args()
    if args.plan:
        install(args)
        return
    os.umask(0o077)
    try:
        fd = os.open('/run/pricetag-installer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except PermissionError as error:
        raise ValueError('run with sudo on the RHEL host') from error
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another installer is running') from None
        resolve_metering_branch(args)
        preflight(args.mode, args.metering_revision, args.maas_tls_bundle, args.maas_tls_self_signed)
        install(args)


def cli():
    """Report failures consistently and close the private log on every exit."""
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, EOFError, KeyboardInterrupt) as error:
        print(f'\nInstallation stopped during: {STAGE}', file=sys.stderr)
        print(str(error) or type(error).__name__, file=sys.stderr)
        if LOG_PATH:
            print(f'Details: sudo tail -n 80 {LOG_PATH}', file=sys.stderr)
        print('No files or volumes were automatically deleted. A generated self-signed MaaS bundle is '
              'removed on failure. Fix the failed stage and use the manual steps; if configuration was '
              'already prepared, inspect it before running sudo scripts/pricetag/start.', file=sys.stderr)
        sys.exit(1)
    finally:
        if LOG is not None:
            LOG.close()


if __name__ == '__main__':
    cli()
