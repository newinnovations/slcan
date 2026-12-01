$run = 0

while ($true) {
    $run++
    Write-Output "=== Run #$run ==="

    # Capture both stdout and stderr, print live to the terminal, and store in $output
    uv run test-boards.py --port-a COM5 --port-b COM6 2>&1 | Tee-Object -Variable output

    # Stop if "17/17 passed" is missing from the output
    if (-not ($output -match [regex]::Escape("17/17 passed"))) {
        Write-Error "Failure detected on run #$run!"
        exit 1
    }
}

