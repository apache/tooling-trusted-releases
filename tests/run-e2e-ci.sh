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

echo "Building and running ATR e2e tests against the built image..."
if docker compose up atr e2e --build --abort-on-container-exit --exit-code-from e2e
then
  exit_code=0
else
  exit_code=$?
  echo "ERROR: e2e tests failed with exit code ${exit_code}"
  echo "Server logs:"
  docker compose cp atr:/opt/atr/state/hypercorn/logs/hypercorn.log - 2>/dev/null \
    | tar -xO 2>/dev/null \
    | tail -n 200 || true
fi

# Clean up
docker compose down -v

exit "${exit_code}"
