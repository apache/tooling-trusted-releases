# 12. Authentication security

**Up**: [Developer guide](developer-guide)

**Prev**: `11.` [Tasks](tasks)

**Next**: `13.` [Sessions](sessions)

**Sections**:

* [Overview](#overview)
* [OAuth architecture and security responsibilities](#oauth-architecture-and-security-responsibilities)
* [Transport security](#transport-security)
* [Browser security requirements](#browser-security-requirements)
* [Web authentication](#web-authentication)
* [API authentication](#api-authentication)
* [GitHub Actions OIDC](#github-actions-oidc)
* [SSH authentication](#ssh-authentication)
* [Token lifecycle](#token-lifecycle)
* [Secret rotation](#secret-rotation)
* [Adaptive response](#adaptive-response)
* [Audit Logging](#audit-logging)
* [Security properties](#security-properties)
* [Implementation references](#implementation-references)

## Overview

ATR uses several authentication mechanisms depending on the access method:

* **Web interface**: ASF OAuth provides browser-based sessions
* **API**: Personal Access Tokens (PATs) authenticate users to obtain short-lived JSON Web Tokens
  (JWTs), which then authenticate API requests
* **SSH**: Temporary SSH keys authenticate automated uploads from GitHub Actions workflows

All mechanisms require encrypted transport (HTTPS or SSH). Authentication verifies the identity of
users, while authorization (covered in [Authorization security](authorization-security)) determines
what actions they can perform.

## OAuth architecture and security responsibilities

ATR participates in several authentication protocols but does not implement an OAuth Authorization
Server. Understanding which roles ATR fills is important for knowing which security requirements
apply to ATR versus external services.

### ATR's roles

**OAuth Client.** ATR delegates user authentication to the ASF OAuth service at `oauth.apache.org`
via the [ASFQuart](https://github.com/apache/infrastructure-asfquart) framework. ATR redirects users
to the ASF authorization endpoint, receives an authorization code in the callback, and immediately
exchanges that code for session data. ATR does not store authorization codes, issue OAuth tokens, or
manage OAuth client registrations.

**OIDC Relying Party.** For [uploads from GitHub Actions](github-actions-uploads), ATR validates
OIDC ID tokens issued by GitHub Actions (`token.actions.githubusercontent.com`). ATR verifies the
token signature using the provider's JWKS endpoint, checks the issuer, audience, expiration, and
expected claims, and enforces actor identity requirements that differ between project workflows and
ATR distribution workflows. ATR does not issue OIDC tokens. See
[GitHub Actions OIDC](#github-actions-oidc) below for full detail.

**Resource Server.** ATR issues its own short-lived JWTs (30-minute TTL, HS256) for API access.
These are a custom API authentication mechanism, not OAuth access tokens or refresh tokens. See
[API authentication](#api-authentication) below.

### What ATR does not implement

ATR does not implement any OAuth Authorization Server functionality: there is no authorization
endpoint, no token endpoint with OAuth grant type handling, no authorization code generation or
lifetime management, no client registration, no refresh token issuance or rotation, and no support
for the Implicit or Resource Owner Password Credentials flows.

### ASVS applicability

The OWASP ASVS V10.4 requirements target OAuth Authorization Servers. Because ATR is not an
Authorization Server, V10.4.1 through V10.4.5 (redirect URI validation, authorization code
single-use and lifetime, grant type restrictions, refresh token replay mitigation) are the
responsibility of `oauth.apache.org`, not ATR.

The ASVS sections applicable to ATR are V10.2 (OAuth Client) and V10.3 (OAuth Resource Server). The
OAuth client security controls that ATR implements are described in the sections below.

### OAuth client security controls

* **State parameter**: Generated with `secrets.token_hex(16)` and enforced as single-use (removed
  immediately on callback). Stale states expire after 900 seconds.
* **Authorization code exchange**: Codes received from `oauth.apache.org` are exchanged immediately
  over HTTPS and are never stored locally.
* **Session cookies**: Configured with `Secure`, `HttpOnly`, `SameSite=Strict`, and the `__Host-`
  prefix.
* **Session lifetime**: Enforced with a configurable absolute maximum (default 72 hours).
* **TLS enforcement**: All outbound requests to OAuth and OIDC endpoints use a hardened TLS context
  via [`util.create_secure_ssl_context()`](/ref/atr/util.py).

## Transport security

All ATR routes, on both the website and the API, require HTTPS using TLS 1.2 or newer. This is enforced at the httpd layer in front of the application. Plain HTTP requests to the API are rejected with HTTP 421. Other plain HTTP requests are redirected to HTTPS.

Tokens and credentials must never appear in URLs, as URLs may be logged or cached. They must only be
transmitted in request headers or POST bodies over HTTPS.

## Browser security requirements

Browsers using the ATR web application must support the security features below to receive the intended protection. The requirements are defined by feature rather than browser name or version.

| Feature | Expected browser behavior |
| --- | --- |
| HTTPS | Use TLS 1.2 or newer and validate the server certificate. |
| HTTP Strict Transport Security | Enforce `Strict-Transport-Security` after receiving it over HTTPS, including its `includeSubDomains` setting. |
| Content Security Policy | Enforce the policy in `Content-Security-Policy`, including limits on resource loading, form submission, and framing. |
| Session cookies | Accept cookies and enforce `Secure`, `HttpOnly`, `SameSite=Strict`, and the `__Host-` prefix rules. |
| Referer header | Send a `Referer` header from the ATR origin with website `POST` requests. |
| Frame protection | Enforce `frame-ancestors` in the content security policy and `X-Frame-Options: DENY` to prevent other pages from framing ATR. |
| Content types | Honor `X-Content-Type-Options: nosniff` when handling response content types. |
| Referrer policy | Enforce `Referrer-Policy: same-origin` so requests to other origins omit the referrer. |
| Window isolation | Enforce `Cross-Origin-Opener-Policy: same-origin` to separate ATR windows from other origins. |
| Resource isolation | Enforce `Cross-Origin-Resource-Policy: same-origin` so other origins cannot load ATR responses in `no-cors` mode. |
| Browser permissions | Enforce the restrictions in `Permissions-Policy` on features such as the camera, microphone, and clipboard. |
| Response caching | Honor `Cache-Control: no-store` where ATR sends it. |

ATR sets Content Security Policy, Permissions Policy, and the default cache policy for application responses in [server.py](/ref/atr/server.py). The httpd frontend proxy supplies the other response headers listed above. Deployments that bypass this proxy must supply those headers separately. Session cookie settings are in [config.py](/ref/atr/config.py).

The httpd configuration also sets separate CSP sandbox policies for user directories and the static release catalog. Those policies apply to content served directly by httpd, outside of the ATR application.

### When features are unavailable

ATR does not detect support for these browser features or show a warning or block access because support is missing. A browser that ignores a header, directive, or cookie attribute loses the protection that it provides. Other supported protections still apply. For example, either `frame-ancestors` or `X-Frame-Options` can prevent framing when the other is unsupported. Successful access does not confirm that the browser meets these requirements.

If the browser does not enforce HSTS, a request made over plain HTTP can reach the network before httpd redirects or rejects it. The `Secure` cookie attribute still keeps the session cookie off of that request if the browser supports it.

On website routes, the CSRF check rejects `POST`, `PUT`, `PATCH`, and `DELETE` requests when the browser does not send cookies. It also rejects them when the `Referer` header is missing or does not come from the ATR origin. These CSRF failures show the normal HTTP 400 error page with the reason for the failure. The API is exempt from this CSRF check.

ATR also checks the Fetch Metadata headers `Sec-Fetch-Site` and `Sec-Fetch-Mode`. For methods other than `GET`, `HEAD`, and `OPTIONS`, this guard returns HTTP 403 for requests marked `cross-site` and for browser navigations to API routes. If the headers are absent, this guard accepts the request. On website routes, a CSRF failure returns HTTP 400 before this guard runs. Authentication, authorization, and CSRF checks still apply where required. They do not replace missing browser protections.

## Web authentication

### ASF OAuth integration

Browser users authenticate through [ASF OAuth](https://oauth.apache.org/api.html). The
authentication flow works as follows:

1. User clicks "Sign in" on the ATR website
2. ATR redirects the user to the ASF OAuth service
3. User authenticates with their ASF credentials
4. ASF OAuth redirects the user back to ATR with session information
5. ATR creates a server-side session linked to the user's ASF UID

The session is managed by [ASFQuart](https://github.com/apache/infrastructure-asfquart), which
handles the OAuth handshake and session cookie management.

The OAuth service sends the browser back to the host in ATR's `APP_HOST` setting, not to the host
in the `Host` header of the request, which the client chooses. Logging out is a `POST` from ATR's
own pages and is subject to the CSRF check above. A `GET` is answered with a 405. See
[ASF modules](asf-modules#oauth-authentication) for how these are configured.

### Session management

Sessions are stored server-side. The browser receives only a session cookie that references the
server-side session data. Session cookies are configured with security attributes:

* `HttpOnly` - prevents JavaScript access to the cookie
* `Secure` - cookie is only sent over HTTPS
* `SameSite=Strict` - provides CSRF protection for most requests

Session data includes the user's ASF UID and is used to authorize requests. The session expires
after a configured maximum lifetime (default 72 hours), a period of inactivity, or when the user
logs out.

### Session caching

Authorization data fetched from LDAP (committee memberships, project participation) is cached in
[`principal.Cache`](/ref/atr/principal.py) (Cache) for performance. The cache has a TTL of 300
seconds, defined by `cache_for_at_most_seconds`. After the TTL expires, the next request will
refresh the cache from LDAP.

## API authentication

API access uses a two-token system: Personal Access Tokens (PATs) for long-term credentials and JSON
Web Tokens (JWTs) for short-term API access.

### Personal Access Tokens (PATs)

Committers can obtain PATs from the `/tokens` page on the ATR website. PATs have the following
properties:

* **Validity**: 180 days from creation, while LDAP account is still active
* **Expiry reminders**: ATR emails the owner of a user PAT 14 days and 3 days before it expires
* **Format**: New PATs are Noisy Secrets using the `releases.apache.org` namespace
* **Storage**: ATR stores only SHA3-256 hashes, never the plaintext PAT
* **Revocation**: Users can revoke their own PATs at any time; admins can revoke all PATs for any
  user via the "Revoke user tokens" tab of the admin Users dashboard
* **IP restriction**: A system-level PAT may optionally be bound to one or more IPs or CIDRs, separated by
  commas. When set, JWT issuance is refused from any other address, and JWTs already issued from the
  PAT are rejected from any other address too. Administrators can change the restriction on the
  System tokens tab
* **Purpose**: PATs are used solely to obtain JWTs; they cannot be used directly for API access

Only authenticated committers (signed in via ASF OAuth) can create PATs, either on the `/tokens` page
or by approving a [sign in by the command line client](#signing-in-from-the-command-line-client).
Each user can have multiple active PATs.

PATs are rejected if the user who created them has been banned in or removed from LDAP.

### Signing in from the command line client

The `atr login` command of the [client](client-guide) gets a PAT without the user copying one from
the `/tokens` page. The user signs in to ATR in their browser, with ASF OAuth as usual, and approves.
ATR never sees the client and the browser as one party, so the exchange is built like the OAuth
authorization code flow for native apps ([RFC 8252](https://datatracker.ietf.org/doc/html/rfc8252))
with PKCE ([RFC 7636](https://datatracker.ietf.org/doc/html/rfc7636)):

1. The client makes a random `state` and a random PKCE verifier, and listens on a port of the
   loopback address `127.0.0.1` that the operating system chooses
2. The client opens `/tokens/client` in the browser, with the port, the `state`, and the S256
   challenge of the verifier in the query string, and the ASF UID that it expects if it has one
   configured. None of these is a secret
3. The page requires a web session, so a user who is not signed in goes through ASF OAuth first. It
   names the account and the port, and asks the user to approve. It refuses if the client expects
   another account than the one that is signed in, or if the session is an administrator browsing
   as the user
4. When the user approves, ATR stores the hash of a new one-time code with the user's ASF UID and
   the challenge, and sends the browser to `http://127.0.0.1:<port>/callback` with the code and the
   `state`
5. The client checks the `state`, and POSTs the code and the verifier to `/api/client/login`, with
   the PAT that it was using before if it had one
6. ATR deletes the stored code, checks its expiry and that the verifier matches the challenge, checks
   that the account is still active in LDAP, and then creates a PAT and issues a JWT from it. The
   response has both
7. The client checks that the account in the response is the one that it expected, and stores
   nothing if it is not

```text
POST /api/client/login
Content-Type: application/json

{"code": "one_time_code", "verifier": "pkce_verifier", "replaces": "previous_pat_token_value"}
```

```json
{"asfuid": "username", "pat": "pat_token_value", "jwt": "jwt_token_value", "expires": 1713547200}
```

The PAT is an ordinary user PAT, labelled `atr client login` with the time it was made. Everything
in [Personal Access Tokens](#personal-access-tokens-pats) applies to it, including the email that
ATR sends its owner when it is created, so a sign in that the user did not make does not go
unnoticed. The JWT is an ordinary JWT issued from that PAT.

The flow has the following properties:

* **Approval cannot be forged**: showing the page changes nothing. The approval is a `POST` from
  that page, which is subject to the CSRF check and the Fetch Metadata check described in
  [Browser security requirements](#browser-security-requirements)
* **The code only goes to the user's own computer**: ATR builds the address it sends the browser to
  from the fixed host `127.0.0.1` and the fixed path `/callback`. Only the port comes from the
  request, and it must be a number from 1024 to 65535
* **The code is useless without the verifier**: the code passes through the browser and its history,
  but the exchange also needs the verifier, which never leaves the client process. Somebody who sees
  the code of a sign in that the client started cannot exchange it. This says nothing about a link
  that somebody else made: whoever makes the link chooses the challenge, and has its verifier. What
  limits such a link is that the code only goes to the user's own computer, and that the user has
  to approve
* **Own session only**: the approval has to come from the user's own session. A session in which an
  administrator is browsing as the user is refused, by the page and again by the storage layer
* **The expected account**: a client that has an ASF UID configured sends it, and the page does not
  offer approval to any other account. The approval form names the account that the page was shown
  to, whether or not the client sent one, and the approval is refused if the browser is signed in
  as another account by the time that the form is sent. The link can be changed before it reaches
  ATR, so the client
  also compares the account in the response with the one it expected, and stores nothing if they
  differ. A client that is signing in for the first time has no account to expect, and says which
  account it has been signed in as
* **One attempt, briefly**: a code is valid for two minutes. The exchange deletes it before checking
  anything else, so it gets one attempt whether or not that attempt succeeds, and of two concurrent
  attempts at most one can find it
* **Stored as a hash**: ATR stores only the SHA3-256 of the code, as it does for a PAT. Codes that
  were never exchanged are pruned by the maintenance task
* **Nothing is created before the exchange**: approving creates only the code. The PAT is made when
  the client redeems it, so an approval that is never completed leaves no credential behind. If
  anything fails after the PAT is stored and before the response is made, the PAT is deleted, as the
  client would never receive it
* **Revocation ends pending sign ins**: when a user revokes a PAT, an administrator revokes a user's
  or everybody's PATs, or the account is banned or deleted, the user's approved sign ins that have
  not been exchanged yet are deleted too
* **Signing in again replaces the PAT**: the client sends the PAT that it was using, and ATR revokes
  it once the new one is issued, if it belongs to the same user and an earlier client sign in made
  it. A PAT that the user created on the `/tokens` page is never revoked this way, as it may be in
  use elsewhere
* **Rate limited**: approvals are limited to `10` per hour for one user, and exchanges to `20` per
  hour for one client address

The page cannot tell whether the program listening on the port is the client, or who made the link
that brought the user to it. A user who approves a sign in that they did not start gives a PAT to
whatever is listening on that port of their computer, in the same way as a user who pastes a PAT
into the wrong program. The page therefore tells the user to approve only if they have just run
`atr login` themselves.

The address that the browser is sent to after approval has the code in it, and is a credential until
the client has used it or two minutes have passed. Both pages tell the user not to share it. The
link to the approval page is also visible to other users of a shared computer, in the arguments of
the browser process. One of them could open it in their own browser and approve as themselves, so
that the client is given a PAT for their account and not the user's. The check of the expected
account stops this for a client that has one, and the client's statement of which account it is
signed in as is what a first sign in has.

### JSON Web Tokens (JWTs)

To access protected API endpoints, users must first obtain a JWT by exchanging their PAT. This is
done by POSTing to `/api/jwt/create`:

```text
POST /api/jwt/create
Content-Type: application/json

{"asfuid": "username", "pat": "pat_token_value"}
```

On success, the response contains a JWT and the time it expires, in seconds since the Unix epoch:

```json
{"asfuid": "username", "jwt": "jwt_token_value", "expires": 1713547200}
```

JWTs have the following properties:

* **Algorithm**: HS256 (HMAC-SHA256)
* **Validity**: 30 minutes from creation
* **Claims**: `sub` (ASF UID), `iss` (issuer), `aud` (audience), `iat` (issued at), `nbf` (not
  before), `exp` (expiration), `jti` (unique token ID)
* **Storage**: JWTs are stateless; ATR does not store issued JWTs

The JWT is used in the `Authorization` header as a bearer token:

```text
Authorization: Bearer jwt_token_value
```

### Token handling

The [`jwtoken`](/ref/atr/jwtoken.py) module handles JWT creation and verification. Protected API
endpoints declare a header auth scheme (`auth_scheme=api_auth.Auth.BEARER` or `SYSTEM_BEARER`); the
route then runs `jwtoken.authenticate()`, which extracts the JWT from the `Authorization` header,
verifies its signature and required claims, and makes the user's ASF UID available to the handler.
Verification applies a deliberate two minute leeway to the time based JWT checks to tolerate small
clock skew between ATR and API clients.

### System tokens

Most PATs belong to a committer and are tied to their LDAP account. ATR also supports *system
tokens*: PATs minted for a trusted service caller rather than a person, flagged with `is_system` in
the database. A system PAT has no owning user, so its `asfuid` is null; the administrator who minted
it is recorded in `created_by`, which is always set on every PAT. The JWT a system PAT mints carries
a fixed service identity, `system`, which has no LDAP account. System tokens are restricted to
foundation administrators; committers cannot create them from the `/tokens` page.

A system token is exchanged for a JWT at `/api/jwt/create`, requesting the `system` identity. The
resulting JWT carries an additional `atr_sys` claim and `system` as its subject. Because that identity has no
LDAP account, verification skips the LDAP active check for these JWTs. It still re-validates the
backing PAT on every request, so revoking the PAT immediately invalidates every JWT issued from it.
Two further checks apply: a system JWT must be backed by a system PAT, and its subject must be
`system`. The creating administrator and the PAT name are recorded in the audit log when the JWT is
issued.

Endpoints that should accept only system tokens declare `auth_scheme=api_auth.Auth.SYSTEM_BEARER` on
their `@api.typed` route, which rejects ordinary user JWTs. The committee membership check that
gates committer-driven writes does not apply, so any committee authorisation for these endpoints
must be established by the calling service before it reaches ATR. The only such endpoint at present
is `/project/config`, which the `.asf.yaml` processor uses to create and update projects.

## GitHub Actions OIDC

GitHub Actions workflows authenticate to ATR using OIDC tokens issued by GitHub
(`token.actions.githubusercontent.com`). ATR uses this mechanism in two distinct contexts with
different authorization requirements, described below.

### Token validation

All OIDC-authenticated endpoints share the same cryptographic validation, implemented in
`jwtoken.verify_github_oidc`. The caller then applies context-specific checks on top.

**Header safety.** Before any other processing, ATR inspects the unverified JWT header and rejects
any token that contains `jku`, `x5u`, or `jwk` fields. These fields could redirect key lookup to an
attacker-controlled endpoint.

**JWKS retrieval.** ATR fetches the JWKS URI from GitHub's OIDC discovery document
(`token.actions.githubusercontent.com/.well-known/openid-configuration`) over a hardened TLS session
(`util.create_secure_session`). The resulting URI is then validated: its hostname must be
`token.actions.githubusercontent.com` and its scheme must be `https`. This prevents a compromised or
redirected discovery response from substituting a different key set.

**Signature and standard claims.** The token is verified using RS256 with the key obtained from
JWKS. The `iss` must be `https://token.actions.githubusercontent.com`, the `aud` must be
`atr-test-v1`, and both `exp` and `iat` must be present.

**Enterprise and environment claims.** Four additional claims are checked against hardcoded expected
values: `enterprise` must be `the-asf`, `enterprise_id` must match the ASF GitHub enterprise,
`repository_owner` must be `apache`, and `runner_environment` must be `github-hosted`. Together
these constrain the token to workflows running inside the ASF GitHub enterprise, on official
GitHub-hosted runners, under the `apache` organisation.

**Trigger event.** The `event_name` claim must be `push`, `release` or `workflow_dispatch`. For these
events the `ref` and `sha` in the token are the ones a committer chose to run. Tokens from any other
event are rejected, including `pull_request_target` and `workflow_run`, where the token carries the
default branch's `ref` while the workflow runs on behalf of somebody else's change. A token from
either of those two events is logged as an authentication failure and sends the warning email,
because it is what an attack through a project's workflow would send. A token refused for any other
event is logged but sends no email, because it comes from a workflow's configuration and would
otherwise arrive on every such run.

### Project workflows

A workflow in an `apache/*` project repository can upload release artifacts to its own ATR project.
The upload action is defined in [tooling-actions](https://github.com/apache/tooling-actions) and
called from the project's own repository.

**Actor requirement.** After cryptographic validation, `interaction.validate_trusted_jwt` checks
that `actor_id` resolves to a human committer: it performs an LDAP lookup to map the numeric GitHub
user ID to an ASF UID. If `actor_id` belongs to the ASF Infrastructure service account instead, the
request is rejected. The committer must have their GitHub account registered in LDAP.

**Uploads.** The upload endpoints (`/publisher/ssh/register`, `/publisher/jwt/create` and
`/publisher/release/source`) go through `interaction.compose_project_for_payload`. The request gives
the project, and ATR never searches for one. The project must exist and be active, its committee
must have `github_oidc_enabled` set and hold an automated release signing key
(`interaction.ci_builds_enabled`), and the token's `repository` must be in
`Project.upload_repositories`, which is the project's `apache/` GitHub repositories in lower case.
The token's `run_attempt` must be `1`, because GitHub keeps the original `actor` on a re-run and the
token has no claim for who re-ran it. The writer then requires the actor to be a member of the
project's committee or one of its release managers. A request with no project is matched to the
one project whose upload restrictions hold the workflow's path and which lists the repository.

**Upload restrictions.** A project can have a `ProjectSecurityOptions` row holding the workflow
paths, ref type and ref patterns that an upload has to match, which the UI calls its GitHub OIDC
restrictions. `interaction.compose_project_for_payload` checks the token's `workflow_ref` and `ref`
against them with `upload_restrictions.problem`, for a project found either way. Only a member of
the project's committee can write the row, through `upload_restrictions_set` on the committee member
writer. It is not on `Project` or `ReleasePolicy`, so `/project/config`, a full synchronization and
the `.asf.yaml` export don't touch it. ATR does not check that a ref a restriction allows is
protected on GitHub.

**Embargoed releases.** A project JWT or a project workflow's SSH key cannot create, upload to or
download an embargoed release. Each refusal is the one that the same request gets for a release
that is past its draft, so these credentials can't be used to find out that an embargoed release
exists.

**Vote and finish.** `/publisher/vote/resolve`, `/publisher/release/announce` and
`/publisher/distribution/record` go through `interaction._trusted_project`, which validates the
`repository` and `workflow_ref` claims against the vote and finish workflow paths stored on the
project's release policy. Only workflow paths on record are accepted, and no page or route writes
them, so no project can register a workflow for these endpoints and an arbitrary workflow in an
`apache/*` repo cannot invoke them. The committee must hold an automated release signing key. The
PMC's setting for uploads from GitHub Actions and the project's upload restrictions are not checked
here.

### ATR distribution workflows

ATR uses a separate set of endpoints to orchestrate distribution to third-party platforms such as
Maven Central. These workflows live in [tooling-actions](https://github.com/apache/tooling-actions)
and are triggered by ATR itself, not by project committers.

**Trust chain.** An authenticated committer initiates a release distribution through ATR. ATR
dispatches the workflow via the ASF Infrastructure service account, passing the required context
(including the SSH public key) into the workflow. The workflow runs on GitHub Actions and calls back
to ATR with a GitHub OIDC token.

**Actor requirement.** `interaction.trusted_jwt_for_dist` checks that `actor_id` matches
`GITHUB_TRUSTED_ROLE_NID`, the hardcoded numeric ID of the ASF Infrastructure service account. If
`actor_id` belongs to a human committer instead, the request is rejected. The check uses the numeric
ID, which is stable across account renames.

The OIDC token proves that the callback came from a workflow ATR itself started. The original
authorization is inherited from the committer who initiated the distribution in ATR — the service
account carries no privileges of its own beyond triggering the workflow.

The workflow also carries the originating committer's ASF UID as a parameter. ATR trusts this value
because the service account gate already establishes that only ATR could have dispatched the
workflow, and ATR embedded the UID when it did so.

**Signing keys.** Maven Central verifies signatures with keys from public keyservers, not from `KEYS` files. For a project whose PMC has turned on keyserver uploads, ATR reads the `.asc` signatures inside the Njord bundles that the `maven` tag delivers, and uploads each committee certificate which issued one of them to `keyserver.ubuntu.com`. Certificates which are not linked to the committee in ATR, or which reflection has flagged as removed from `KEYS`, are never uploaded. Before ATR first uploads a version of a certificate, it verifies one of the bundle's signatures with it, so that a signature which only names a key can't publish it. Uploads run as the ATR system account and are recorded in the audit log. Development servers never contact the keyserver, and nothing is sent for an embargoed release until it is published to SVN.

### SSH key scope

In both cases, the workflow calls ATR's SSH registration endpoint (`/publisher/ssh/register` for
project workflows, `/distribute/ssh/register` for distribution workflows), which generates a
temporary SSH key bound to the specific project. The key cannot be used for any other project, and
`ssh.SSHServer` checks this before it looks anything up, so a key can't be used to find out what
exists in other projects. Distribution workflows only download, so their keys are read-only: a key
whose `github_nid` is `GITHUB_TRUSTED_ROLE_NID` can't be used to upload, because only the
distribution registration endpoint accepts that actor. The identity attached to the key differs:
for project workflows it is the committer resolved via LDAP from the OIDC `actor_id`; for
distribution workflows it is the committer's ASF UID passed through the workflow, trusted because
only the service account — which only ATR can trigger — could have put it there.

**Single-use registration.** An OIDC token registers a key once.
`storage.writers.ssh.add_workflow_key` has `storage.writers.tokens.consume_workflow_jti` record the
token's `jti` in `workflowjti` before it inserts the key, so a token replayed within its validity
window fails on the primary key and mints nothing. The `jti` is committed on its own, so a
registration that fails after that point has still used the token. Rows are pruned once the
token's own `exp` has passed. `/publisher/jwt/create` and `/publisher/release/source` record the
`jti` in the same way. Tokens are not single-use across the vote, finish and distribution
endpoints, because a workflow mints one token per job and presents it to several of them.

### Project JWTs

A workflow that uploads through the HTTP API and not rsync calls `/publisher/jwt/create`, which
exchanges its OIDC token for a project JWT. The checks are the ones `/publisher/ssh/register`
makes, including that the actor is a member of the project's committee or one of its release
managers, and the exchange records the OIDC token's `jti` in the same `workflowjti` table, so one
OIDC token yields a key or a JWT and never both.

A project JWT is an ATR JWT, limited in these ways:

* **Routes.** It carries an `atr_prj` claim naming one project. `jwtoken.verify` refuses a token with
  that claim unless its caller asks for project JWTs, and `api_auth.authenticate_header` asks only
  for a route whose auth scheme is `bearer_project`, which is `release/create`, `release/store`,
  `distribution/stage` and `distribution/stage/repository`. A new route has to opt in before a
  project JWT can reach it.
* **Project.** On those routes `api_auth.authorize_project` compares the project in the request
  with the one in the claim before the handler runs, and before any upload body is read.
* **Lifetime.** It lasts five minutes from the exchange, with no leeway and no refresh. A workflow
  that needs longer requests a new OIDC token and exchanges again. Authentication happens when a
  request starts, so an upload that takes longer than five minutes is not cut off.

Each project JWT has a `workflowjwt` row under its own `jti`, holding the project, the user, the
OIDC claims and its expiry. `jwtoken.verify` reads the row on every request and refuses the token if
the row is missing, revoked, expired, or names a different project or user. An administrator who
revokes a user's API tokens revokes their unexpired project JWTs too, and revoking every user's
tokens revokes every unexpired project JWT, which is recorded and reported apart from the PATs.

The row also holds the source commit and the `declare_sources` choice that the workflow gave at the
exchange. `release/store` passes these and the OIDC claims to the revision writer, as the SSH server
does for an rsync upload, so the revision gets the same `.github-tp.json` record and the same
protection and compare checks. A `source_commit` in the `release/store` query string is refused for
a project JWT, because the commit is fixed at the exchange.

## SSH authentication

ATR provides an SSH server for rsync file upload, and for automated release artifact uploads from
GitHub Actions workflows. This is a distinct authentication pathway from the web and API mechanisms
described above.

### Authentication mechanism

The SSH server supports only public key authentication — password authentication is disabled and
rejected. The authentication flow accepts SSH keys for rsync connections from the user, or,
depending on the route, is tightly integrated with the GitHub Actions OIDC workflows described in
the previous section:

1. A GitHub Actions workflow authenticates to ATR via OIDC (see
   [GitHub Actions OIDC](#github-actions-oidc) above) and calls the SSH key
   registration endpoint.
2. ATR generates a temporary SSH key pair, stores the public key in the database with a 20-minute
   TTL, and returns the private key to the workflow.
3. The workflow uses the private key to connect to ATR's SSH server and upload release artifacts via
   rsync.
4. The SSH server validates the presented public key against the database, checking existence,
   expiration, and project binding.

Each such SSH key is bound to a specific project context and cannot be used for any other project.
See [SSH key scope](#ssh-key-scope) above for how the key binding differs between project Trusted
Publishing and ATR distribution workflows.

### SSH server configuration

The SSH server in [`ssh.py`](/ref/atr/ssh.py) applies a hardened security configuration. Cipher
suites, key exchange algorithms, and MAC algorithms are restricted to those approved by the Hardened
OpenSSH Server v9.9 policy from [ssh-audit](https://www.ssh-audit.com/). Only algorithms supported
by both the policy and the asyncssh library are enabled.

## Token lifecycle

The relationship between authentication methods and tokens:

```text
ASF OAuth (web login)
    │
    ├──▶ Web Session ──▶ Web Interface Access
    │
    ├──▶ Client sign in approval ──▶ One-time code (2 min) ──▶ PAT (180 days), as below
    │
    └──▶ PAT Creation ──▶ PAT (180 days)
                              │
                              └──▶ JWT Exchange ──▶ JWT (30 min)
                                                       │
                                                       ├──▶ API Access
                                                       │
                                                       └──▶ GitHub OIDC Workflow
                                                                 │
                                                                 └──▶ SSH Key (20 min)
                                                                          │
                                                                          └──▶ rsync Upload
```

For web users, authentication happens once via ASF OAuth, and the session persists until logout or
expiration. For API users, the flow is: obtain a PAT once (via the web interface, or by approving a
sign in by the command line client there), then exchange it
for JWTs as needed (JWTs expire quickly, so this exchange happens frequently in long-running
scripts). For automated uploads, the flow extends further: a GitHub Actions workflow authenticates
via OIDC, registers a temporary SSH key, and uses it to upload artifacts via rsync.

## Secret rotation

ATR generates three signing keys in `<STATE_DIR>/secrets/generated` when they are missing, and loads them into memory at startup:

| Key | File | Purpose | Effect of replacement |
| --- | --- | --- | --- |
| JWT signing key | `jwt_secret_key.txt` | Signs API JWTs | Existing JWTs are rejected, and clients must obtain new ones |
| Session signing key | `apptoken.txt` | Signs session cookies and CSRF tokens | Existing cookies and form tokens are rejected, and users sign in again. Session records in the database are not deleted |
| SSH host key | `ssh_host_key` | Identifies the SSH server to clients | The host key fingerprint changes |

Each key must be replaced at planned maintenance before two years have passed since it was generated or last rotated, and immediately if compromise of the key is suspected. Rotation is a manual operational task, and ATR does not track key ages or rotate these keys by itself. This policy applies to these three keys only.

ASVS 5.0.0 requirements [13.1.4 and 13.3.4](https://github.com/OWASP/ASVS/blob/v5.0.0_release/5.0/en/0x22-V13-Configuration.md) ask for a documented rotation schedule for critical secrets, and for secrets to expire and be rotated according to it, but they do not set an interval or require automatic rotation. The two year maximum follows the upper limit that §5.3.6 of [NIST SP 800-57 Part 1 Rev. 5](https://doi.org/10.6028/NIST.SP.800-57pt1r5) suggests for symmetric and private authentication keys.

The operator responsible for the deployment keeps an operational record of the date each key was generated or last rotated, and its expiry date, by which it must next be replaced. The operator shares that record only with authorized verifiers; it is not published. Verification does not require access to the keys themselves.

To replace all three keys in one maintenance window:

1. Stop ATR.
2. Remove `jwt_secret_key.txt`, `apptoken.txt`, and `ssh_host_key` from `<STATE_DIR>/secrets/generated`, leaving the rest of the state directory unchanged.
3. Start ATR, which generates each missing key, with mode `0400` for the JWT signing key and SSH host key and mode `0600` for `apptoken.txt`.
4. Publish the new SSH host key fingerprint over an authenticated channel, such as the HTTPS site banner in *Admin → System → Site banner*, so that clients that pin the host key can update it. Clients should not disable host key checking.
5. Update the operational record with the new dates.

The JWT signing key can also be replaced without a restart from the *Rotate JWT key* tab in *Admin → Users*. This writes a new key file, puts it into use immediately so that every existing JWT is rejected, and records the rotation in the audit log. The operational record is then updated in the same way.

Editing or removing the key files while ATR is running does not rotate them, because ATR keeps using the keys that it holds in memory.

## Adaptive response

ATR does not currently implement any adaptive responses such as progressive delays or challenge page
in its own authentication code. Its response to repeated failures is fixed rather than adaptive.
Ordinary web requests are limited to `100` requests per minute and `1000` per hour. The limiter
groups traffic by authenticated ASF UID when a session exists, and by client address otherwise. API
requests have their own ceiling of `500` requests per hour. The JWT issue endpoints on the website
and the API are tighter at `100` requests per hour. When an HTTP limit is exceeded, ATR returns
`429 Too Many Requests`. For API responses it also includes `retry_after` when the limiter provides
one.

Those limits are applied before a request is authenticated, so they can only group requests by
session, Bearer JWT or client address. The workflow token exchanges take a GitHub OIDC token
from runners that share addresses between unrelated projects, so `/publisher/ssh/register`,
`/publisher/jwt/create`, `/publisher/release/source` and `/distribute/ssh/register` have a second
limit applied from inside the handler, once the token is verified. It allows `100` requests per hour
on each route for one committer in one project, and counts a request whether or not the exchange
then succeeds.
Before the token is verified these routes allow `100` requests per hour from one client address,
which is loose enough for shared runners and is there because verifying a token calls GitHub.

`ratelimit.check` does the counting for limits of this kind, in the same store as the other limits
and with the same `429`. Any handler can call it with a key made from values it has verified. A
refusal is logged with the limit and the key it was counted under.

SSH follows the same general policy. ATR allows at most `100` SSH connections per minute from one
client address. It also allows at most `10` successful SSH authentications per minute for one ASF
UID. If either limit is exceeded then ATR closes the connection.

Browser sign in is delegated to `oauth.apache.org`, so ATR does not process passwords and does not
define how the ASF OAuth service handles repeated password failures. The credentials that ATR does
verify directly are long random PATs, ATR signed JWTs, and public keys. For those mechanisms, ATR
relies on fixed throttling, short token lifetimes, PAT and LDAP revalidation, and prompt revocation
rather than challenge based escalation.

There is one automatic containment step that goes beyond a simple reject: when LDAP marks an account
as inactive, ATR revokes that user's sessions, PATs, and SSH keys.

**Revoke all user PATs** in *Admin → Users* deletes ordinary user PATs and invalidates JWTs issued
from them. System tokens, browser sessions, and SSH keys are unaffected. Afterwards, the
administrator can email the affected owners, edit the site banner, or finish without a notice. Each
revocation saves its own recipient list, and the email goes To the initiating administrator and BCC
to the other affected owners, once per owner. Only the subject and message are editable. Sending
queues a background task and consumes the saved notice, to prevent duplicate submissions, and
delivery failures are shown in *Admin → System → Tasks*. Multi-recipient emails share one SMTP
connection and use batches of up to 100 recipients, with failures reported per address.

ATR also does not ship with built in alert thresholds or automatic blocking rules for repeated
failures. Instead it writes authentication events to `<STATE_DIR>/audit/daily/YYYY-MM-DD.jsonl` and
request summaries to `<STATE_DIR>/logs/requests.log`.

## Audit Logging

The daily audit logs at `<STATE_DIR>/audit/daily/YYYY-MM-DD.jsonl` contain authentication events
under the logger `atr.auth`, alongside storage and submitted-key events. Authentication events
include authentication success/failures, token issuance/revocation, and anything else that would be
relevant to authentication when investigating a potential security issue.

Each entry is also tagged with the `request_id` and `source_ip` of the originating request, where
one is in scope, so auth events can be correlated with the request summaries in
`<STATE_DIR>/logs/requests.log`. Both are pulled from the request log context rather than passed at
the call site.

This log is logged to by calling the specialised methods on atr.log (all args passed below as kwargs
for readability):

```python
import atr.log as log

log.auth_success(type="ssh", asfuid="arm")
log.auth_failure(type="oauth", reason="account_not_found", asfuid="sbp")
log.auth_event(event="pat_bulk_revoke", asfuid="akm", by="wave") # In this case, everything after asfuid is free-kwargs for additional log context

```

ATR records an `embargo_denied` event with the `release_key` whenever it refuses a request for an embargoed release that exists, whether the request was anonymous or came from an authenticated user who cannot view the release. This covers web pages, including an anonymous visit to a page that redirects to log in, the API, and SSH. Requests for releases that do not exist, embargoed releases left out of lists, writes that `ensure_release_writable` refuses, and ordinary authentication, CSRF, validation and rate limit failures are not recorded in this way, because they are usually routine. *Admin → Users → Embargo denials* shows the newest 250 denials from the last 30 days. Each denial also sends every administrator an admin notification about the release, which is not repeated until it is dismissed. The denied requester is never notified, because that would reveal that the release exists.

## Security properties

### Web sessions

* Server-side storage prevents client-side tampering
* Session cookies are protected against XSS (`HttpOnly`) and transmission interception (`Secure`)
* `SameSite` attribute provides baseline CSRF protection (ATR also uses CSRF tokens in forms)

### Personal Access Tokens

* Stored as SHA3-256 hashes
* Can be revoked immediately by the user or in bulk by administrators
* Limited purpose (only for JWT issuance) reduces impact of compromise
* Long validity (180 days) balanced by easy revocation

### JSON Web Tokens

* Short validity (30 minutes) limits exposure window
* Signed with a server secret initialized at startup
* Stateless design means no database lookup required for verification

### SSH keys

* Persistent SSH keys are deleted when an admin revokes keys for a user
* Workflow SSH keys (20-minute TTL) can be immediately revoked via a `revoked` flag
* LDAP account status is checked during SSH authentication, rejecting banned or deleted accounts
* Administrators can revoke all SSH keys for a user via the admin interface

### Credential protection

Tokens must be protected by the user at all times:

* Never include tokens in URLs
* Never log tokens
* Never commit tokens to source control
* Report compromised tokens to ASF security immediately

## Implementation references

* [`principal.py`](/ref/atr/principal.py) - Session caching and authorization data
* [`server.py`](/ref/atr/server.py) - Default web rate limits, 429 handling, and request logging
* [`blueprints/api.py`](/ref/atr/blueprints/api.py) - API wide rate limiting
* [`api/__init__.py`](/ref/atr/api/__init__.py) - Tighter API limits for JWT creation
* [`ratelimit.py`](/ref/atr/ratelimit.py) - Limits a handler applies after authentication
* [`jwtoken.py`](/ref/atr/jwtoken.py) - JWT creation, verification, and decorators;
  `verify_github_oidc` implements the OIDC validation chain
* [`blueprints/api_auth.py`](/ref/atr/blueprints/api_auth.py) - per-endpoint auth level decorators,
  including `system_bearer`
* [`db/interaction.py`](/ref/atr/db/interaction.py) - `validate_trusted_jwt` implements the service
  account authorisation, `trusted_jwt_for_dist` implements gating based on the service account
* [`ldap.py`](/ref/atr/ldap.py) - Account deactivation handling and credential revocation
* [`storage/writers/tokens.py`](/ref/atr/storage/writers/tokens.py) - Token creation, deletion, and
  admin revocation; the one-time codes of client sign ins
* [`get/tokens.py`](/ref/atr/get/tokens.py) - The approval page for a client sign in
* [`post/tokens.py`](/ref/atr/post/tokens.py) - Tighter web limits for JWT issuance and token
  management; approval of a client sign in
* [`shared/tokens.py`](/ref/atr/shared/tokens.py) - Validation of client sign in requests, and the
  loopback address that the code is sent to
* [`ssh.py`](/ref/atr/ssh.py) - SSH server implementation, authentication, and rsync handling
* [`storage/writers/ssh.py`](/ref/atr/storage/writers/ssh.py) - SSH key management and admin
  revocation
