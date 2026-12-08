/*
 *  Licensed to the Apache Software Foundation (ASF) under one
 *  or more contributor license agreements.  See the NOTICE file
 *  distributed with this work for additional information
 *  regarding copyright ownership.  The ASF licenses this file
 *  to you under the Apache License, Version 2.0 (the
 *  "License"); you may not use this file except in compliance
 *  with the License.  You may obtain a copy of the License at
 *
 *    http://www.apache.org/licenses/LICENSE-2.0
 *
 *  Unless required by applicable law or agreed to in writing,
 *  software distributed under the License is distributed on an
 *  "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 *  KIND, either express or implied.  See the License for the
 *  specific language governing permissions and limitations
 *  under the License.
 */

// The name box is only read for a new project, so it's disabled while an existing project is
// chosen
document.addEventListener("DOMContentLoaded", () => {
	for (const select of document.querySelectorAll("select[data-name-input]")) {
		const nameInput = document.getElementById(select.dataset.nameInput);
		if (!nameInput) continue;
		const sync = () => {
			nameInput.disabled = select.value !== "";
		};
		select.addEventListener("change", sync);
		sync();
	}
});
