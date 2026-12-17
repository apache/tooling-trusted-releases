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

set -efu

_url_of_urls="[URL_OF_URLS]"
_curl_extra="[CURL_EXTRA]"

# shellcheck disable=SC2086
curl ${_curl_extra} -fsS "$_url_of_urls" | while IFS= read -r _url_and_path
do
  [ -n "$_url_and_path" ] || continue
  _url=${_url_and_path%% *}
  _path=${_url_and_path#* }

  printf "Downloading %s\n" "$_path" || :
  # shellcheck disable=SC2086
  curl ${_curl_extra} --location --proto-redir =https --create-dirs -fsS "$_url" -o "$_path"
done
