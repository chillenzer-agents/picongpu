#!/bin/bash
# BEGIN-PICONGPU-UPLOAD-OUTPUT
# run after the simulation has completed; uploads the complete organised run
# directory (input/, tbg/, submission_information.txt, link_results.sh,
# .cwl_cache/, ...) to runs/<run_uuid>/output/ on shared_repo_branch
picongpu upload-output my_run

# dry run: print the inventory (selected/excluded/skipped entries, largest
# files, extension breakdown) without touching the shared repository;
# exits 3 when the upload would be rejected by the size policy
picongpu upload-output my_run --dry-run

# exclude the workflow cache (repeatable; replaces configured excludes)
picongpu upload-output my_run --exclude .cwl_cache

# tune the size policy (defaults: 10 GB total, 3 GB per file, 20000 entries)
# and skip only per-file violations, recording them in the manifest
picongpu upload-output my_run \
    --max-total-size 20GB --max-file-size 4GiB --max-files 50000 \
    --exclude .cwl_cache --skip-oversized

# optional overrides for shared_repo / shared_repo_branch / shared_repo_cache
picongpu upload-output my_run --repository /path/to/shared.git --branch main --cache /path/to/cache
# END-PICONGPU-UPLOAD-OUTPUT
