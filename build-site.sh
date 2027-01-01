#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

work=$(mktemp -d)
trap 'rm -r -- "$work"' EXIT
runtime_revision=4e04be62628cf3cc22529c53d6ba58ad14639569
release=https://github.com/cppstudio-io/wasm-clang-runtime/releases/download/v0.1.0
fetch() {
    curl --fail --silent --show-error --location --retry 3 --retry-all-errors "$1" --output "$2"
}

fetch "https://codeload.github.com/cppstudio-io/wasm-clang-runtime/tar.gz/$runtime_revision" "$work/runtime.tgz"
fetch "$release/clang22-noeh" "$work/clang.wasm"
fetch "$release/sysroot22.tar" "$work/sysroot.tar"
(
    cd "$work"
    sha256sum --check <<'EOF'
e01346e33b31a3b3359a317450502bd4feb78cd6ca7fed08aca8601f9ff8834d  clang.wasm
d991c621cdf9b4640c2cd4aa21abb08491c2ae6ef9917cac5c6065553604bcec  sysroot.tar
EOF
)
mkdir "$work/upstream" "$work/sysroot"
tar -xzf "$work/runtime.tgz" -C "$work/upstream" --strip-components=1
tar --warning=no-unknown-keyword -xf "$work/sysroot.tar" -C "$work/sysroot"

# Rebuild the memory filesystem used by the browser Clang runtime.
clang="${CLANG:-clang}"
wasm_ld="${WASM_LD:-wasm-ld}"
memfs="$work/upstream/src/memfs"
target=(--target=wasm32-wasi --sysroot="$work/sysroot" -isystem "$work/sysroot/include/wasm32-wasip1")
"$clang" "${target[@]}" -O2 \
    -c "$memfs/memfs.c" -o "$work/memfs.o"
"$clang" "${target[@]}" -O2 \
    -DSTB_SPRINTF_IMPLEMENTATION -x c -c "$memfs/stb_sprintf.h" -o "$work/stb.o"
"$wasm_ld" --no-entry --export-dynamic --allow-undefined --initial-memory=4194304 \
    "$work/memfs.o" "$work/stb.o" "$work/sysroot/lib/wasm32-wasip1/libc.a" \
    -o "$work/memfs.wasm"

npm pack pyodide@0.29.3 --silent --pack-destination "$work"
mkdir -p _site/runtime/pyodide
tar -xzf "$work/pyodide-0.29.3.tgz" -C _site/runtime/pyodide --strip-components=1 \
    package/pyodide.js package/pyodide.asm.js package/pyodide.asm.wasm \
    package/python_stdlib.zip package/pyodide-lock.json package/README.md
cp .nojekyll index.html style.css app.js worker.js varsnake.py _site/
cp "$work/upstream/src/shared.js" "$work/upstream/"{LICENSE,LICENSE.llvm,NOTICE} \
    "$work/memfs.wasm" _site/runtime/
gzip -n -c "$work/clang.wasm" > _site/runtime/clang.wasm.gz
gzip -n -c "$work/sysroot.tar" > _site/runtime/sysroot.tar.gz
