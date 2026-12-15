# ATR developer guide

This is a guide for developers of ATR, explaining how to make changes to the ATR source code. For
more information about how to contribute those changes back to us, please read the
[contribution guide](how-to-contribute). If you want to release with ATR, see the
[documentation](.) instead.

## Table of contents

* `1.` [Overview of the code](overview-of-the-code)
* `2.` [How to contribute](how-to-contribute)
* `3.` [Code conventions](code-conventions)
* `4.` [Code policies](code-policies)
* `5.` [Build processes](build-processes)
* `6.` [Running the server](running-the-server)
* `7.` [Running and creating tests](running-and-creating-tests)
* `8.` [Database](database)
* `9.` [Storage interface](storage-interface)
* `10.` [User interface](user-interface)
* `11.` [Tasks](tasks)
* `12.` [Authentication security](authentication-security)
* `13.` [Sessions](sessions)
* `14.` [Authorization security](authorization-security)
* `15.` [Input validation](input-validation)
* `16.` [Dependency updates](dependency-updates)
* `17.` [TLS security configuration](tls-security-configuration)
* `18.` [API and CLI reference](reference-api-cli)
* `19.` [API documentation policy](api-documentation-policy)
* `20.` [ASF modules](asf-modules)
* `21.` [Resource management](resource-management)
* `22.` [SBOM architecture](sbom-architecture)
* `23.` [File handling](file-handling)
* `24.` [Application logs](application-logs)
* `25.` [Admin interface](admin-interface)

## Security documentation

ATR is security-critical infrastructure for the Apache Software Foundation. Before contributing, you
should familiarize yourself with our security practices:

* [Authentication security](authentication-security) - How users authenticate to ATR via ASF OAuth
  and API tokens
* [Authorization security](authorization-security) - The role-based access control model and LDAP
  integration
* [Input validation](input-validation) - Data validation patterns and injection prevention
* [File handling](file-handling) - Upload limits, archive validation and downloads

For reporting security vulnerabilities, see
[SECURITY.md](https://github.com/apache/tooling-trusted-releases/blob/main/SECURITY.md) in the
repository root.
