#!/bin/sh

# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

# Fail if syft emits a CycloneDX spec version the bundled CLI cannot validate.

set -eu

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

printf 'placeholder\n' > "$work/placeholder.txt"
syft "$work" -o cyclonedx-json > "$work/sbom.cdx.json" 2>/dev/null

spec="$(sed -n 's/.*"specVersion"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$work/sbom.cdx.json" | head -n1)"
printf 'syft emits CycloneDX spec %s\n' "$spec"

if out="$(cyclonedx validate --fail-on-errors --input-format json --input-file "$work/sbom.cdx.json" 2>&1)"
then
  printf 'PASS: CDX CLI validates syft output - both agree on spec %s\n' "$spec"
else
  printf 'FAIL: CDX CLI cannot validate syft output spec %s\n%s\n' "$spec" "$out" >&2
  exit 1
fi
