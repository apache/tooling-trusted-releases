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

// Each platform has its own names for the namespace and package fields, and
// some have no namespace or no checksum field, so show the fields as the
// selected platform knows them. This is only a convenience - the server
// checks both per platform regardless, so if the script doesn't run the form
// keeps its general wording and every field stays visible.

// The label's own text comes first, ahead of any required marker
function setLabel(label, text) {
	if (label?.firstChild && text) label.firstChild.nodeValue = text;
}

document.addEventListener("DOMContentLoaded", () => {
	const platforms = document.getElementById("distribution-platforms");
	const select = document.querySelector("select[name='platform']");
	const input = document.getElementById("owner_namespace");
	const row = input?.closest(".row");
	if (!platforms || !select || !input || !row) return;

	const fields = JSON.parse(platforms.dataset.fields);
	const namespaceLabel = row.querySelector("label");
	const namespaceHelp = row.querySelector(".form-text");
	// The form for a project's expected distributions has a field for several packages, with its own label
	const packageLabel = document.querySelector("label[for='package']");
	const checksum = document.getElementById("checksum");
	const checksumRow = checksum?.closest(".row");

	const apply = () => {
		const wording = fields[select.value];
		if (!wording) return;
		const hidden = wording.namespace === null;
		// Toggle Bootstrap's .d-none rather than the hidden attribute: this is a
		// .row element, and .row { display: flex } would otherwise win over the
		// user-agent [hidden] rule and leave the field showing.
		row.classList.toggle("d-none", hidden);
		// A namespace left over from another platform would be refused
		if (hidden) input.value = "";
		setLabel(namespaceLabel, wording.namespace);
		if (namespaceHelp && wording.namespace_help)
			namespaceHelp.textContent = wording.namespace_help;
		setLabel(packageLabel, wording.package);
		// ATR compares a checksum on some platforms only, and refuses one on the others
		checksumRow?.classList.toggle("d-none", !wording.checksum);
		if (checksum && !wording.checksum) checksum.value = "";
	};

	select.addEventListener("change", apply);
	apply();
});
