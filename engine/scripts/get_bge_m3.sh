#!/usr/bin/env bash
# Download the BGE-M3 embedding model (MIT licence, 2.3 GB) into a directory of its
# own, at a fixed version, and check it. A stopped download continues when run again.
#
#   scripts/get_bge_m3.sh ~/models/bge-m3
set -euo pipefail

folder="${1:?usage: $0 <directory>}"
from="https://huggingface.co/BAAI/bge-m3/resolve/5617a9f61b028005a4858fdac845db406aefb181/onnx"

mkdir -p "$folder"
cd "$folder"
for file in Constant_7_attr__value tokenizer.json model.onnx model.onnx_data; do
  [ -f "$file" ] && continue
  curl --fail --silent --show-error --location --retry 5 --continue-at - \
    --output "$file.part" "$from/$file"
  mv "$file.part" "$file"
done

sums() {
  cat <<'SUMS'
f84251230831afb359ab26d9fd37d5936d4d9bb5d1d5410e66442f630f24435b  model.onnx
1eebfb28493f67bba03ce0ef64bfdc7fc5a3bd9d7493f818bb1d78cd798416b4  model.onnx_data
6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790  tokenizer.json
SUMS
}
if command -v sha256sum >/dev/null; then sums | sha256sum -c; else sums | shasum -a 256 -c; fi
echo "Put BGE_M3_DIR=$PWD in engine/.env"
