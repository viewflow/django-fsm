#!/bin/sh
# Run TLC on every configuration. Usage: tests/spec/check.sh path/to/tla2tools.jar
set -eu
jar=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
spec=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$spec"/*.tla "$spec"/*.cfg "$work/"
cd "$work"

tlc() {
    java -Xmx1g -jar "$jar" -workers "$2" -config "$1.cfg" durable.tla > "$1.log" 2>&1
}

for config in dedup no-dedup; do
    if ! tlc "$config" 2; then
        cat "$config.log"
        echo "FAIL: $config"
        exit 1
    fi
    echo "ok: $config, $(grep -o '[0-9,]* distinct states found' "$config.log" | tail -1)"
done

# Use one worker so competing violations cannot race to report first.
expect_violation() {
    config=$1
    expected="$2 is violated"
    if tlc "$config" 1 || ! grep -Fq "$expected" "$config.log"; then
        cat "$config.log"
        echo "FAIL: $config should report: $expected"
        exit 1
    fi
    echo "ok: $config reports: $expected"
}

expect_violation unsafe 'Invariant AtMostOneEffect'
expect_violation live-sender 'Invariant AtMostOneEffect'
expect_violation unsafe-reconcile 'Action property ValidCompletion'
expect_violation no-via 'Action property ValidCompletion'
expect_violation nocas 'Action property FreshWrites'
