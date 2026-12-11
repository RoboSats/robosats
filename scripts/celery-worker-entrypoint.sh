#!/bin/sh
run_forever() {
    while true; do
        "$@"
        sleep 1
    done
}

run_forever celery -A robosats worker -n payments@%h -Q payments --concurrency=2 --loglevel=INFO &
run_forever celery -A robosats worker -n notify@%h -Q notify --concurrency=2 --max-tasks-per-child=1 --loglevel=INFO &
run_forever celery -A robosats worker -n default@%h -Q celery --concurrency=2 --max-tasks-per-child=4 --max-memory-per-child=200000 --loglevel=INFO &
wait
