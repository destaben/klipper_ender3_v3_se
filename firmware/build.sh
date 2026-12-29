#!/bin/sh
# Build one Klipper firmware and check its interface before keeping it.
# Usage: build.sh <klipper-src> <main|mmu> <config-file> <out-dir>
# Writes klipper.bin, klipper.dict and SHA256SUMS to <out-dir>.
set -eu

src=$1
board=$2
config=$3
out=$4
here=$(cd "$(dirname "$0")" && pwd)

make -C "$src" clean >/dev/null
cp "$config" "$src/.config"
make -C "$src" olddefconfig >/dev/null
make -C "$src" -j"$(nproc)"
python3 "$here/check_dict.py" "$board" "$src/out/klipper.dict"
mkdir -p "$out"
cp "$src/out/klipper.bin" "$src/out/klipper.dict" "$out/"
(cd "$out" && sha256sum klipper.bin klipper.dict >SHA256SUMS)
