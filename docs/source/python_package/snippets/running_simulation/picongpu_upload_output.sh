#!/bin/bash
# BEGIN-PICONGPU-UPLOAD-OUTPUT
# run after the simulation has completed; uploads the resolved output directory
# to runs/<run_uuid>/output/ on the configured shared_repo_branch
picongpu upload-output my_run

# optional overrides for shared_repo / shared_repo_branch / shared_repo_cache
picongpu upload-output my_run --repository /path/to/shared.git --branch main --cache /path/to/cache
# END-PICONGPU-UPLOAD-OUTPUT
