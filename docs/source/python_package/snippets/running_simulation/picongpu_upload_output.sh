#!/bin/bash
# BEGIN-PICONGPU-UPLOAD-OUTPUT
# run after the simulation has completed; uploads the complete organised run
# directory (input/, tbg/, submission_information.txt, link_results.sh,
# .cwl_cache/, ...) to runs/<run_uuid>/output/ on every configured archive
# target whose content includes "output"
picongpu upload-output my_run

# publish only to specific configured archive targets (repeatable)
picongpu upload-output my_run --archive primary --archive mirror

# dry run: print the per-target inventory (selected/excluded/skipped entries,
# largest files, extension breakdown) without touching any archive repository;
# exits 3 when any selected target would be rejected by the size policy
picongpu upload-output my_run --dry-run

# exclude the workflow cache (repeatable; replaces each target's configured list)
picongpu upload-output my_run --exclude .cwl_cache

# tune the size policy for all selected targets (defaults: 10 GB total,
# 3 GB per file, 20000 entries) and skip only per-file violations, recording
# them in each target's manifest
picongpu upload-output my_run \
    --max-total-size 20GB --max-file-size 4GiB --max-files 50000 \
    --exclude .cwl_cache --skip-oversized
# END-PICONGPU-UPLOAD-OUTPUT
