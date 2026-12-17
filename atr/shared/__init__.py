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

from typing import Final

import atr.shared.announce as announce
import atr.shared.committees as committees
import atr.shared.compose as compose
import atr.shared.distribution as distribution
import atr.shared.draft as draft
import atr.shared.finish as finish
import atr.shared.ignores as ignores
import atr.shared.keys as keys
import atr.shared.keyserver as keyserver
import atr.shared.projects as projects
import atr.shared.published as published
import atr.shared.resolve as resolve
import atr.shared.revisions as revisions
import atr.shared.sbom as sbom
import atr.shared.start as start
import atr.shared.test as test
import atr.shared.tokens as tokens
import atr.shared.upload as upload
import atr.shared.user as user
import atr.shared.vote as vote
import atr.shared.voting as voting

# |         1 | RSA (Encrypt or Sign) [HAC]                        |
# |         2 | RSA Encrypt-Only [HAC]                             |
# |         3 | RSA Sign-Only [HAC]                                |
# |        16 | Elgamal (Encrypt-Only) [ELGAMAL] [HAC]             |
# |        17 | DSA (Digital Signature Algorithm) [FIPS186] [HAC]  |
# |        18 | ECDH public key algorithm                          |
# |        19 | ECDSA public key algorithm [FIPS186]               |
# |        20 | Reserved (formerly Elgamal Encrypt or Sign)        |
# |        21 | Reserved for Diffie-Hellman                        |
# |           | (X9.42, as defined for IETF-S/MIME)                |
# |        22 | EdDSA [I-D.irtf-cfrg-eddsa]                        |
# - https://lists.gnupg.org/pipermail/gnupg-devel/2017-April/032762.html

algorithms: Final[dict[int, str]] = {
    1: "RSA",
    2: "RSA",
    3: "RSA",
    16: "Elgamal",
    17: "DSA",
    18: "ECDH",
    19: "ECDSA",
    20: "Elgamal",
    21: "Diffie-Hellman",
    22: "Ed25519",
    25: "X25519",
    26: "X448",
    27: "Ed25519",
    28: "Ed448",
    30: "ML-DSA-65+Ed25519",
    31: "ML-DSA-87+Ed448",
    32: "SLH-DSA-SHAKE-128s",
    33: "SLH-DSA-SHAKE-128f",
    34: "SLH-DSA-SHAKE-256s",
    35: "ML-KEM-768+X25519",
    36: "ML-KEM-1024+X448",
}


__all__ = [
    "algorithms",
    "announce",
    "committees",
    "compose",
    "distribution",
    "draft",
    "finish",
    "ignores",
    "keys",
    "keyserver",
    "projects",
    "published",
    "resolve",
    "revisions",
    "sbom",
    "start",
    "test",
    "tokens",
    "upload",
    "user",
    "vote",
    "voting",
]
