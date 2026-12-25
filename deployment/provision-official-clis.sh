#!/usr/bin/env bash
# Run by Dot inside the approved Linux sandbox to provision official CLIs offline from verified tarballs.
# Verifies tarball SRI hashes BEFORE extraction, builds npm node_modules layout, computes binary SHA-256,
# writes provisioning.json and verifies --version + --help contract INSIDE real bwrap isolation.
# Does NOT run any inference and does NOT open any network listener.
set -euo pipefail

TARBALL_DIR="${1:-}"
PROVISION_ROOT="${2:-/workspace/Cove-Upstream-Lab/.runtime-provision/cli-provision}"
if [[ -z "$TARBALL_DIR" || ! -d "$TARBALL_DIR" ]]; then
  echo "Usage: $0 <dir-with-4-sri-verified-tarballs> [provision_root]" >&2
  exit 2
fi
mkdir -p "$PROVISION_ROOT"

python3 - "$TARBALL_DIR" "$PROVISION_ROOT" <<'PY'
import base64, hashlib, json, os, sys, tarfile, tempfile
from pathlib import Path

tb_dir = Path(sys.argv[1])
prov_root = Path(sys.argv[2])

specs = {
    'claude': {
        'packages': [
            ('@anthropic-ai/claude-code', 'claude-code-2.1.358.tgz', '2.1.358',
             'sha512-vOhjx8df1dHH0dG1bIX7ww+xQaYmbZYbAgwHYNZzLPq78/iDfGthO9tBUbtu2sSuLacgtzAUTRrjlXWq/KfX6A=='),
            ('@anthropic-ai/claude-code-linux-x64', 'claude-code-linux-x64-2.1.358.tgz', '2.1.358',
             'sha512-hJzq7K+oWwLZAe6VlpCAvk2WE3ZQKybzSveBE3a+9VD5ICQHkoc+J5wu1aiabJuTafMImHES9i9CQYI6LfF1KA=='),
        ],
        'pkg': '@anthropic-ai/claude-code',
        'platformPkg': '@anthropic-ai/claude-code-linux-x64',
        'sri': 'sha512-vOhjx8df1dHH0dG1bIX7ww+xQaYmbZYbAgwHYNZzLPq78/iDfGthO9tBUbtu2sSuLacgtzAUTRrjlXWq/KfX6A==',
        'platformSri': 'sha512-hJzq7K+oWwLZAe6VlpCAvk2WE3ZQKybzSveBE3a+9VD5ICQHkoc+J5wu1aiabJuTafMImHES9i9CQYI6LfF1KA==',
    },
    'codex': {
        'packages': [
            ('@openai/codex', 'codex-0.180.0.tgz', '0.180.0',
             'sha512-zzTQhaseqFwVMeOSQmZEsNfdB/WfNwntpu2AQ9LBpolgdCPJswsdPSbjqT4e4jzrUjM/bcNyCtzoVEfk3UUNXA=='),
            ('@openai/codex-linux-x64', 'codex-0.180.0-linux-x64.tgz', '0.180.0-linux-x64',
             'sha512-J4NDVus5omTCK+onN+a8KFUcXmP2ddc3FB/FPikrGQfIU5eJyMZ/5gu5bvp49+9pbbvx2YwO6VDMqmT+arcyQg=='),
        ],
        'pkg': '@openai/codex',
        'platformPkg': '@openai/codex-linux-x64',
        'sri': 'sha512-zzTQhaseqFwVMeOSQmZEsNfdB/WfNwntpu2AQ9LBpolgdCPJswsdPSbjqT4e4jzrUjM/bcNyCtzoVEfk3UUNXA==',
        'platformSri': 'sha512-J4NDVus5omTCK+onN+a8KFUcXmP2ddc3FB/FPikrGQfIU5eJyMZ/5gu5bvp49+9pbbvx2YwO6VDMqmT+arcyQg==',
    },
}

for engine, spec in specs.items():
    target = prov_root / engine
    cli_dir = target / 'npm-root'
    if cli_dir.exists():
        import shutil
        shutil.rmtree(cli_dir)
    nm = cli_dir / 'node_modules'
    nm.mkdir(parents=True)

    for pkg_name, fname, ver, sri in spec['packages']:
        fp = tb_dir / fname
        if not fp.is_file():
            raise SystemExit(f'Missing tarball {fp}')
        data = fp.read_bytes()
        actual_sri = 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode()
        if actual_sri != sri:
            raise SystemExit(f'SRI MISMATCH on {fname}: got {actual_sri}, expected {sri}')
        dest = nm.joinpath(*pkg_name.split('/'))
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fp, 'r:gz') as tf:
            # Extract only safe regular members (no symlinks/path traversal)
            members = []
            for m in tf.getmembers():
                parts = Path(m.name).parts
                if not parts or parts[0] != 'package' or '..' in parts or m.issym() or m.islnk():
                    continue
                rel = Path(*parts[1:])
                m.name = str(rel)
                members.append(m)
            tf.extractall(dest, members=members, filter='data')
        os.chmod(dest / 'package.json', 0o644) if (dest / 'package.json').exists() else None
    print(f'[{engine}] SRI verified and extracted to {cli_dir}')

# Link Python interpreter for preflight runner
sys.path.insert(0, '/opt/cove-integrated-staging-20261224/open-webui/backend/open_webui/cove')
from cli_runner import OfficialCliEngineRunner  # noqa: E402

for engine, spec in specs.items():
    target = prov_root / engine
    cli_dir = target / 'npm-root'
    candidates = []
    for p in sorted(cli_dir.rglob('*')):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(cli_dir).as_posix()
        name = p.name.lower()
        if engine == 'claude' and (name in ('claude', 'claude.exe') or 'claude' in name and not name.endswith('.json') and not name.endswith('.js') and not name.endswith('.md')):
            candidates.append(rel)
        if engine == 'codex' and (name == 'codex.js' or name == 'codex' or name.startswith('codex') and 'bin' in rel):
            candidates.append(rel)
    # Put .js launcher after native candidates for claude, keep codex.js first for codex
    if engine == 'codex':
        candidates.sort(key=lambda r: (0 if r.endswith('bin/codex.js') else 1, r))
    print(f'[{engine}] candidate CLI entrypoints to test in bwrap: {candidates}')

    manifest_path = target / 'provisioning.json'
    found = False
    for rel in candidates:
        full = cli_dir / rel
        os.chmod(full, 0o755)
        sha = hashlib.sha256(full.read_bytes()).hexdigest()
        in_sb = '/opt/cove-cli/' + rel
        m = {
            'provider': 'official-npm',
            'package': spec['pkg'],
            'version': '2.1.358' if engine == 'claude' else '0.180.0',
            'sri': spec['sri'],
            'platformPackage': spec['platformPkg'],
            'platformSri': spec['platformSri'],
            'cliDir': str(cli_dir),
            'binaryRelpath': rel,
            'binaryInSandbox': in_sb,
            'binarySha256': sha,
            'installedAt': __import__('time').time(),
        }
        manifest_path.write_text(json.dumps(m, indent=2), encoding='utf-8')
        manifest_path.chmod(0o600)
        runner = OfficialCliEngineRunner(provision_root=prov_root, allow_test_double=False)
        st = runner.provisioning_status(engine, verify_runtime=True)
        print(f'[{engine}] tried {rel}: available={st["available"]} reason={st["reason"][:180]}')
        if st['available']:
            found = True
            break
    if not found:
        raise SystemExit(f'FAILED to verify an official {engine} binary inside bwrap. Engine stays DISABLED in UI.')
    print(f'[{engine}] OFFICIAL CLI PROVISIONED AND VERIFIED IN BWRAP: {manifest_path}')
PY
