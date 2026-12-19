#!/bin/bash -eu
# Build the atheris fuzz targets in fuzz/ for ClusterFuzzLite.
# Follows the official Python integration guide:
# https://google.github.io/clusterfuzzlite/build-integration/python-lang/

pip3 install .

for fuzzer in $(find "$SRC/taken/fuzz" -name '*_fuzzer.py'); do
  fuzzer_basename=$(basename -s .py "$fuzzer")
  fuzzer_package=${fuzzer_basename}.pkg
  # A standalone package keeps the fuzzer working whatever Python the
  # runner image ships.
  pyinstaller --distpath "$OUT" --onefile --name "$fuzzer_package" "$fuzzer"
  # Execution wrapper. taken is pure Python, so no sanitizer library is
  # preloaded (the guide says to drop LD_PRELOAD in that case).
  echo "#!/bin/sh
# LLVMFuzzerTestOneInput for fuzzer detection.
this_dir=\$(dirname \"\$0\")
ASAN_OPTIONS=\$ASAN_OPTIONS:symbolize=1:external_symbolizer_path=\$this_dir/llvm-symbolizer:detect_leaks=0 \
\$this_dir/$fuzzer_package \"\$@\"" > "$OUT/$fuzzer_basename"
  chmod +x "$OUT/$fuzzer_basename"
  # Dictionary and seed corpus, picked up by name.
  cp fuzz/json.dict "$OUT/$fuzzer_basename.dict"
  (cd "fuzz/corpus/$fuzzer_basename" && python3 -m zipfile -c "$OUT/${fuzzer_basename}_seed_corpus.zip" ./*)
done
