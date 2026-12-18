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

if [ $# -ne 1 ]
then
  echo "Usage: fix_order.sh <filename>" >&2
  exit 2
fi

file="$1"
tmp="$$.tmp.py"
backup="$HOME/.fix_order.backup.py"
script_dir="$(dirname "$0")"

uv run --frozen python3 "$script_dir/fix_order.py" "$file" > "$tmp"
status=$?
if [ $status -ne 0 ]
then
  rm -f "$tmp"
  exit $status
fi

if cmp -s "$file" "$tmp"
then
  rm -f "$tmp"
else
  cp "$file" "$backup"
  diff -u "$file" "$tmp" || :
  mv "$tmp" "$file"
fi
