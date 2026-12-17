#!/bin/bash -eu
# Zależności z hashami, jak w obrazie dodatku; atheris jest już w obrazie bazowym.
pip3 install --require-hashes -r "$SRC/vultron/vultron/requirements.txt"
for fuzzer in "$SRC"/vultron/fuzz/fuzz_*.py; do
  compile_python_fuzzer "$fuzzer" --paths "$SRC/vultron/vultron"
done
