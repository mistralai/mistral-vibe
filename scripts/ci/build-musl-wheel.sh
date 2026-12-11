#!/usr/bin/env bash
set -Eeuo pipefail

readonly IMAGE='quay.io/pypa/musllinux_1_2_x86_64@sha256:dc96c1f69b8a6241bcc8175a8d89b1caf0dccf959ff111a2272c42747af38350'
readonly UV_SHA256='1bc4be1be0a000f893b0d1db97906cf392b63fa22fda9a0ecf33d0d4bbb4bc9a'
readonly RUSTUP_SHA256='e6599a1c7be58a2d8eaca66a80e0dc006d87bbcf780a58b7343d6e14c1605cb2'
output=
qualification=
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out-dir | --qualification-dir)
      [[ $# -ge 2 && -n "$2" ]] || { echo "$1 needs a directory" >&2; exit 1; }
      if [[ "$1" == --out-dir ]]; then output="$2"; else qualification="$2"; fi
      shift 2 ;;
    *) echo "Unknown musl build option: $1" >&2; exit 1 ;;
  esac
done
if [[ -n "$output" && -n "$qualification" ]]; then
  echo '--out-dir and --qualification-dir are mutually exclusive.' >&2
  exit 1
fi
project="$(pwd)"
source_root="$(dirname "$project")"
if [[ "$(uname -m)" != x86_64 ]]; then echo 'Musl release builds require an x86_64 host.' >&2; exit 1; fi
mounts=(--volume "$source_root:$source_root")
if [[ -n "$qualification" ]]; then
  mkdir -p "$qualification"
  qualification="$(cd "$qualification" && pwd)"
  mounts+=(--volume "$qualification:/qualification")
else
  output="${output:-dist}"
  mkdir -p "$output"
  output="$(cd "$output" && pwd)"
  mounts+=(--volume "$output:/output")
fi

docker run --rm -i --platform linux/amd64 \
  "${mounts[@]}" --workdir "$project" \
  --env UV_DEFAULT_INDEX --env UV_INDEX_URL --env UV_EXCLUDE_NEWER \
  --env UV_SHA256="$UV_SHA256" --env RUSTUP_SHA256="$RUSTUP_SHA256" \
  --env QUALIFICATION="$qualification" \
  "$IMAGE" bash -s <<'BUILD'
set -Eeuo pipefail
tools="$(mktemp -d)"
curl -fLsS --max-time 180 https://github.com/astral-sh/uv/releases/download/0.11.16/uv-x86_64-unknown-linux-musl.tar.gz -o "$tools/uv.tar.gz"
echo "$UV_SHA256  $tools/uv.tar.gz" | sha256sum -c -
mkdir -p "$tools/bin"
tar -xzf "$tools/uv.tar.gz" -C "$tools/bin" --strip-components=1
export PATH="$tools/bin:/opt/python/cp312-cp312/bin:$HOME/.cargo/bin:$PATH"
curl -fLsS --max-time 180 https://static.rust-lang.org/rustup/archive/1.28.2/x86_64-unknown-linux-musl/rustup-init -o "$tools/rustup-init"
echo "$RUSTUP_SHA256  $tools/rustup-init" | sha256sum -c -
chmod +x "$tools/rustup-init"
"$tools/rustup-init" -y --no-modify-path --profile minimal --default-host x86_64-unknown-linux-musl --default-toolchain none
rustup set auto-self-update disable
if [[ -f harness/rust-toolchain.toml ]]; then toolchain=harness/rust-toolchain.toml
else toolchain=../agents/harness/harness/rust-toolchain.toml
fi
rust_channel="$(sed -n 's/^channel *= *"\(.*\)"/\1/p' "$toolchain")"
rustup toolchain install "$rust_channel" --profile minimal
rustup default "$rust_channel"
export CARGO_BUILD_FLAGS='--no-default-features'
export MATURIN_PEP517_ARGS='--target x86_64-unknown-linux-musl --compatibility musllinux_1_2'
export RUSTFLAGS="${RUSTFLAGS:+$RUSTFLAGS }--remap-path-prefix=$PWD=. --remap-path-prefix=/root/.cargo=.cargo"
if [[ -z "$QUALIFICATION" ]]; then
  uv build --wheel --python /opt/python/cp312-cp312/bin/python --out-dir /output
  wheels=(/output/*-cp312-abi3-musllinux_1_2_x86_64.whl)
  [[ ${#wheels[@]} -eq 1 && -f "${wheels[0]}" ]]
  for version in 312 313 314; do
    environment="$tools/smoke-$version"
    uv venv --python "/opt/python/cp$version-cp$version/bin/python" "$environment"
    UV_CACHE_DIR="$tools/cache-$version" uv pip install --python "$environment/bin/python" --only-binary :all: "${wheels[0]}"
    "$environment/bin/python" scripts/ci/validate-combined-wheel.py
    "$environment/bin/vibe" --version
  done
else
  cp "$tools/bin/uv" /qualification/uv
  uv build --sdist --out-dir /qualification/sdist
  uv build --wheel --python /opt/python/cp312-cp312/bin/python /qualification/sdist/*.tar.gz --out-dir /qualification/sdist-wheel
  mkdir -p "$tools/python-runtimes"
  for version in 312 313 314; do
    cp -aL "/opt/python/cp$version-cp$version" "$tools/python-runtimes/cp$version-cp$version"
    prefix="$tools/python-runtimes/cp$version-cp$version"
    while IFS= read -r elf; do
      dependencies="$(ldd "$elf" 2>&1)" || true
      if grep -Eq 'Error loading shared library|=>[[:space:]]+not found' <<< "$dependencies"; then
        printf '%s\n' "$dependencies" >&2
        exit 1
      fi
      while IFS= read -r library; do
        case "$library" in "$prefix"/* | /lib/ld-musl-* | /lib/libc.musl-*) continue ;; esac
        cp -L "$library" "$prefix/lib/$(basename "$library")"
      done < <(awk '$2 == "=>" && $3 ~ /^\// {print $3}' <<< "$dependencies")
    done < <(find "$prefix" -type f \( -name '*.so' -o -name '*.so.*' -o -name python -o -name python3 -o -name "python3.${version#3}" \))
    while IFS= read -r elf; do
      relative="$(/opt/python/cp312-cp312/bin/python -c 'import os, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$prefix/lib" "$(dirname "$elf")")"
      patchelf --set-rpath "\$ORIGIN/$relative" "$elf"
    done < <(find "$prefix" -type f \( -name '*.so' -o -name '*.so.*' -o -name python -o -name python3 -o -name "python3.${version#3}" \))
    "$prefix/bin/python3" -c 'import ssl, ctypes, bz2, lzma, zlib; print(ssl.OPENSSL_VERSION)'
    tar -czf "/qualification/python-$version.tar.gz" -C "$tools/python-runtimes" "cp$version-cp$version"
  done
fi
BUILD
