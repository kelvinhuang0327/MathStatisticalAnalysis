RSC6 formally registered; worktree v2/rsc1-ranking-result-cache clean at de3fc312, with latest origin/main already merged.
Copied RSC5 read-only acceptance harness into RSC6 output root and changed only its output directory; source clone remains the RSC5 APFS clone.
Focused tests: 42 passed, 1 warning, 16.86s; MSA_PYTEST_BASETEMP=/private/var/folders/tm/ft7d03r14b35h16hbjkjppbs_jv8xm/T/msa-pytest.h1kPPc.
After latest origin/main merge: focused cache/API tests 47 passed, 1 warning, 20.84s; MSA_PYTEST_BASETEMP=/private/var/folders/tm/ft7d03r14b35h16hbjkjppbs_jv8xm/T/msa-pytest.jaaoOV.
K3 key invalidation probe passed: program digest, database identity, exact-expectation cache identity, window, and include_excluded each changed the cache key (real replay clone path; no ranking recomputation in this probe).
Prepared K4 local-service harness: uvicorn binds only 127.0.0.1, records two POWER_LOTTO/FULL response timings and SHA-256, and shuts down only its own server thread.
Initial POWER_LOTTO/FULL attempt failed before calculation because copied harness pointed clone input at RSC6 output; fixed CLONE to the existing RSC5 read-only clone; no ranking result was produced.
Isolated the copied harness cache directory under the RSC6 output root to keep all acceptance artifacts scoped to O.
Restored pre-existing branch progress.md after detecting unrelated content; RSC6 tracked progress now lives in worktree rsc6-progress.md and is pushed in 8c105c9e.
Pre-push hooks passed on progress documentation commit: Ruff and Pyright 0 errors; branch pushed.
Second POWER_LOTTO/FULL attempt failed at process start before calculation with a cache-module import error; direct preflight confirms the worktree package imports correctly. Requeue via the prepared run_one_acceptance.zsh wrapper to set PYTHONPATH inside the actual task process.
A1 POWER_LOTTO FULL: no-cache status=200 bytes=1567318 sha256=3ae09962dbf0254f34d821b8e76291cfb4690410ccf62bab1abf273a46a4cb65 seconds=665.880
A1 POWER_LOTTO FULL: first status=200 miss_before=True bytes=1567318 sha256=3ae09962dbf0254f34d821b8e76291cfb4690410ccf62bab1abf273a46a4cb65 seconds=18.951
A1 POWER_LOTTO FULL: second status=200 seconds=0.088 byte_identical=True difference_bytes=0
K1 POWER_LOTTO FULL PASS: no-cache=665.880s, cache miss=18.951s, second hit=0.088s; 1,567,318 bytes all match, SHA-256 3ae09962dbf0254f34d821b8e76291cfb4690410ccf62bab1abf273a46a4cb65.
A2 restart POWER_LOTTO FULL: cache_file_before=True status=200 seconds=0.106
A2 restart POWER_LOTTO FULL: cache_file_before=True status=200 seconds=0.103
A2 restart POWER_LOTTO FULL: cache_file_before=True status=200 seconds=0.105
K2 POWER_LOTTO FULL PASS: three fresh-process cache hits 0.106s, 0.103s, and 0.105s; all under 2s and SHA-256 matches K1.
K4 PASS: actual uvicorn service bound to 127.0.0.1; two POWER_LOTTO/FULL requests took 0.094s and 0.085s, returned identical 1,567,318-byte body SHA-256 3ae09962dbf0254f34d821b8e76291cfb4690410ccf62bab1abf273a46a4cb65; the harness shut down its own server.
POWER_LOTTO/RECENT_50 via TestClient stalled for >24m with 25s CPU and no replay DB fd or outputs; stopped only the RSC6-owned process. Replaced the acceptance harness client with an actual uvicorn server bound to 127.0.0.1, matching the K4 path that completed successfully.
A1 POWER_LOTTO RECENT_50: no-cache status=200 bytes=222851 sha256=e36ef68c9994bbcaa085e5666fba3813bfa870da617ab58b1f5880af19acf7d2 seconds=2.715
A1 POWER_LOTTO RECENT_50: first status=200 miss_before=True bytes=222851 sha256=e36ef68c9994bbcaa085e5666fba3813bfa870da617ab58b1f5880af19acf7d2 seconds=0.594
A1 POWER_LOTTO RECENT_50: second status=200 seconds=0.072 byte_identical=True difference_bytes=0
A2 restart POWER_LOTTO RECENT_50: cache_file_before=True status=200 seconds=0.077
A2 restart POWER_LOTTO RECENT_50: cache_file_before=True status=200 seconds=0.074
A2 restart POWER_LOTTO RECENT_50: cache_file_before=True status=200 seconds=0.079
K1 POWER_LOTTO RECENT_50 PASS: no-cache=2.715s, cache miss=0.594s, second hit=0.072s; 222,851-byte responses all match, SHA-256 e36ef68c9994bbcaa085e5666fba3813bfa870da617ab58b1f5880af19acf7d2.
K2 POWER_LOTTO RECENT_50 PASS: fresh-process hits 0.077s, 0.074s, and 0.079s; all under 2s.
K3 POWER_LOTTO RECENT_50 PASS: truncated cache file recomputed to byte-identical uncached response (222,851 bytes; SHA-256 e36ef68c9994bbcaa085e5666fba3813bfa870da617ab58b1f5880af19acf7d2) and rewrote cache; read-only cache directory returned the same response without writing a cache file.
