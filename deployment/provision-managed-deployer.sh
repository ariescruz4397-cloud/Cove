#!/usr/bin/env bash
# Operator-only provisioning for fixed, curated dependencies. Never run from generated code.
# Requires explicit approved network for this one setup step, no root or service restart.
set -euo pipefail
if [ "$(id -u)" -eq 0 ]; then echo "Use dedicated unprivileged provisioning account." >&2; exit 1; fi
if [ "$#" -ne 2 ]; then echo "Usage: bash provision-managed-deployer.sh ABSOLUTE_NEW_CACHE_ROOT EXISTING_PYTHON_WITH_PIP" >&2; exit 2; fi
root="$1"
python="$2"
case "$root" in /*) ;; *) echo "Use absolute new cache directory" >&2; exit 2;; esac
test ! -e "$root"
test -x "$python"
umask 077
mkdir -p "$root"/wheels "$root"/npm-cache "$root"/seed
"$python" -m venv "$root/tools"
"$root/tools/bin/python" -m pip --isolated download --no-deps --only-binary=:all: --dest "$root/wheels" pip setuptools wheel
# The fixed curated dependency list is independent of project manifests.
"$root/tools/bin/python" -m pip --isolated download --only-binary=:all: --index-url https://pypi.org/simple --dest "$root/wheels" \
  fastapi 'uvicorn[standard]' sqlmodel psutil httpx pydantic starlette pytest jinja2 python-multipart requests sqlalchemy aiofiles
cat > "$root/seed/package.json" <<'JSON'
{"name":"cove-managed-cache-seed","version":"1.0.0","private":true,"dependencies":{"react":"18.2.0","react-dom":"18.2.0","axios":"1.7.2","recharts":"2.12.5","@vitejs/plugin-react":"4.3.1","typescript":"5.4.5","vite":"5.2.10"}}
JSON
(cd "$root/seed"; npm install --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org --cache "$root/npm-cache")
echo "Provisioned caches; copy/permission them as read-only for the dedicated Cove service user. No live service changed."
echo "COVE_DEPLOY_TOOL_ROOT=$root/tools"
echo "COVE_DEPLOY_WHEELHOUSE=$root/wheels"
echo "COVE_DEPLOY_NPM_CACHE=$root/npm-cache"
