#!/bin/bash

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

# shellcheck source=/dev/null
source .venv/bin/activate

mkdir -p /opt/atr/state 2>/dev/null || true
if [ ! -w /opt/atr/state ]
then
  echo "ERROR: /opt/atr/state is missing or not writable" >&2
  echo "Process user $(id -u):$(id -g); state directory $(stat -c 'uid %u gid %g mode %a' /opt/atr/state 2>/dev/null || echo missing)" >&2
  echo "Run the container as a user that can write to the state directory, or change its ownership to match" >&2
  exit 1
fi

if [ ! -f state/hypercorn/secrets/cert.pem ] || [ ! -f state/hypercorn/secrets/key.pem ]
then
  # The generate-certificates script creates the necessary directories
  python3 scripts/generate-certificates
fi

# Ensure that the permissions of secret files are correct
STATE_DIR=state scripts/check-perms

if [ "${TESTS:-0}" = "1" ] && [ -z "${SVN_PUBLISH_URL:-}" ]
then
  if [ ! -d state/dev-svn-repo/db ]
  then
    svnadmin create state/dev-svn-repo
  fi
  export SVN_PUBLISH_URL="file:///opt/atr/state/dev-svn-repo"
  export SVN_TOKEN="${SVN_TOKEN:-dummy}"
fi

mkdir -p /opt/atr/state/hypercorn/logs
echo "Starting hypercorn on ${BIND}" >> /opt/atr/state/hypercorn/logs/hypercorn.log
mkdir -p /opt/atr/state/launch
cd /opt/atr/state/launch
export PYTHONPATH=/opt/atr
exec hypercorn --worker-class uvloop --reload --bind "${BIND}" \
  --keyfile /opt/atr/state/hypercorn/secrets/key.pem \
  --certfile /opt/atr/state/hypercorn/secrets/cert.pem \
  atr.server:app | tee /opt/atr/state/hypercorn/logs/hypercorn.log 2>&1
