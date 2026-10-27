# deploy_regression-currency: the real currency service, but this "release"
# segfaults ~40 s after start, so the pod crash-loops with growing backoff.
# Built locally and `kind load`ed by scripts/sandbox.py; never pushed anywhere.
FROM ghcr.io/open-telemetry/demo:3.1.0-currency
ENTRYPOINT ["sh", "-c", "/usr/local/bin/currency \"${CURRENCY_PORT}\" & pid=$!; sleep 40; kill -SEGV $pid; wait $pid"]
