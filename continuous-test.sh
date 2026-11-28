#!/usr/bin/env bash

run=0

while true; do
    ((run++))
    echo "=== Run #$run ==="

    # Capture both stdout and stderr, while still printing it live to the terminal
    output=$(python3 test-boards.py 2>&1 | tee /dev/tty)

    # Stop if "17/17 passed" is missing from the output
    if ! grep -qF "17/17 passed" <<< "$output"; then
        echo "Failure detected on run #$run!"
        exit 1
    fi
done
