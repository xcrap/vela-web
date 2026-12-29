#!/bin/bash
# Test all integrations in a disposable container.
set -euo pipefail
export VELA_TEST_MYSQL_HOME=/opt/oracle VELA_TEST_CHROMIUM=/usr/bin/chromium
export VELA_TEST_CLIENTS=/work/.build/web-clients VELA_TEST_BROWSER=1
export NODE_PATH="$VELA_TEST_CLIENTS/node_modules"
"$VELA_TEST_MYSQL_HOME/bin/mysql" --no-defaults --version
"$VELA_TEST_MYSQL_HOME/bin/mysqld" --no-defaults --version
"$VELA_TEST_CHROMIUM" --version
node --version
# The reference compiler emits dependency metadata and creates temporary
# files in its working directory. Only the build tree is writable here.
(cd .build && VELA_DRIVER=reference ../vela --version)
sh packages/vela-web/linux/runtime.sh "$HOME/runtime"
export PATH="$HOME/runtime/bin:$PATH"
fixtures=/work/packages/vela-web/.github/fixtures
mkdir "$VELA_TEST_CLIENTS"
cp "$fixtures/package.json" "$VELA_TEST_CLIENTS/"
for client in vue react svelte; do
    ./vela web new "$VELA_TEST_CLIENTS/new-$client" --frontend "$client"
done
for name in . new-vue new-react new-svelte; do
    cp "$fixtures/$name/package-lock.json" "$VELA_TEST_CLIENTS/$name/"
    (cd "$VELA_TEST_CLIENTS/$name" && npm ci --include=dev --include=optional --ignore-scripts --no-audit --no-fund)
done
export VELA_TEST_CADDY=/usr/bin/caddy VELA_TEST_REDIS_SERVER=/usr/bin/redis-server
python3 -B -W error packages/vela-web/ci.py --framework --require-integrations -v
