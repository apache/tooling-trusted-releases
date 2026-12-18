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

set -eu

cd "$(dirname "$0")"

if [ -z "${1:-}" ]
then
  echo "Usage: $0 <test-pattern>"
  echo "Example: $0 sbom"
  exit 1
fi

echo "Running ATR e2e test: $1 (with reload)"

if ! docker compose ps atr-dev --status running -q 2>/dev/null | grep -q .
then
  echo "Starting ATR dev container..."
  docker compose up atr-dev -d --build --wait
fi

docker compose build e2e-dev
docker compose run --rm e2e-dev pytest "e2e/$1/" -v

echo "Use 'docker compose down atr-dev' to stop the dev container"
