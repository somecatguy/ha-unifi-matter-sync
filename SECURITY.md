# Security policy

## Supported versions

Only the latest release is supported. Security fixes are published as a new
release; older versions are not patched.

## Reporting a vulnerability

Please report vulnerabilities privately using GitHub private vulnerability
reporting: open the Security tab of this repository and choose "Report a
vulnerability". Do not report security problems in public issues, pull
requests or discussions.

Include the affected version, what you observed, and steps to reproduce if you
can. Do not include real UniFi credentials, API keys, Matter pairing codes or
other secrets in a report.

## What to expect

This project is maintained by one person on a best effort basis. There is no
service level agreement. The aim is to acknowledge a report within a week and
to publish a fix as a new release when the report is confirmed.

## Scope

In scope: the code in this repository, including the integration in
`custom_components/unifi_matter_sync/` and its write paths to UniFi Network and
to Matter (commissioning windows and device adds).

Out of scope: vulnerabilities in UniFi firmware or UniFi Network, in Home
Assistant core or its Matter integration, and in other third party software.
Please report those to their own maintainers.
