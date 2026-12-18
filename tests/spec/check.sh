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
    java -Xmx1g -jar "$jar" -workers 2 -config "$1.cfg" durable.tla > "$1.log" 2>&1
}

for config in dedup no-dedup; do
    if ! tlc "$config"; then
        cat "$config.log"
        echo "FAIL: $config"
        exit 1
    fi
    echo "ok: $config, $(grep -o '[0-9,]* distinct states found' "$config.log" | tail -1)"
done

# Negative controls must find their counterexample.
for pair in unsafe:'Invariant AtMostOneEffect is violated' nocas:'Action property FreshWrites is violated'; do
    config=${pair%%:*}
    expected=${pair#*:}
    if tlc "$config" || ! grep -q "$expected" "$config.log"; then
        cat "$config.log"
        echo "FAIL: $config should report: $expected"
        exit 1
    fi
    echo "ok: $config reports: $expected"
done
