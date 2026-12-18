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

echo "Running ATR e2e tests..."

echo "Resetting the ATR dev container so each run starts from a clean database..."
docker compose down atr-dev --volumes >/dev/null 2>&1 || true
docker compose up atr-dev -d --build --wait

if ! docker compose ps atr-dev --status running -q 2>/dev/null | grep -q .
then
  echo "ERROR: the atr-dev container failed to start or crashed during startup"
  echo "Container logs:"
  docker compose logs atr-dev --tail 100
  exit 1
fi

docker compose build e2e-dev
if docker compose run --rm e2e-dev pytest e2e/ -v
then
  :
else
  exit_code=$?
  echo "ERROR: e2e tests failed with exit code ${exit_code}"
  echo "View the container logs with 'docker compose logs atr-dev --tail 100'"
  exit "${exit_code}"
fi

echo "Use 'docker compose down atr-dev' to stop the dev container"
