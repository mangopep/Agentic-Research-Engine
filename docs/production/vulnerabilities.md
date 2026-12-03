# Application Image Findings

!!! info "Status: implemented"
    Assessment of the HIGH findings in release 0.1.0. Reviewed 2026-12-03. Owner: the maintainer. Review again by 2027-01-15, or when a fix appears.

Trivy reports 53 HIGH rows for each architecture. Each row is one package and one CVE, so they come to **13 distinct CVEs**. Both architectures have the same set. None had a fixed Debian package. No CRITICAL findings.

## Assessment

"Exposure" is for this application, based on what the image contains and what the code loads. Nothing was tested by attempting exploitation.

| CVE | Packages (version) | Needs | In this image | Exposure | Action |
|---|---|---|---|---|---|
| CVE-2026-76642, -78409, -78410 | util-linux family (2.41.5-0+deb13u1) | A local user and a matching `/etc/fstab` entry | `mount` is present and set-user-ID; `fstab` is empty | Very low | Set-user-ID bits removed on `main`; ships in the next release |
| CVE-2026-78408 | util-linux family | A privileged operator running `nsenter --join-cgroup` | `nsenter` present, never run | Very low | None |
| CVE-2026-119373, -119374, -119379 | libsqlite3-0 (3.46.1-7+deb13u2) | Attacker-supplied database or changeset | Library present, never loaded | Very low | Recheck if any dependency starts using SQLite |
| CVE-2026-107494, -124709 | OpenSSL (3.5.9-1~deb13u1) | A QUIC connection | `libssl` loaded; neither Python nor the server speaks QUIC | Very low | Update with the base image |
| CVE-2025-69720 | ncurses (6.5+20250216-2) | Running `infocmp` on crafted input | Present, never run | Very low | None |
| CVE-2026-54369 | libacl1 (2.3.2-2+b1) | A privileged process handling attacker paths | Never called; the app runs unprivileged | Very low | None |
| CVE-2026-9538 | perl-base (5.40.1-6+deb13u1) | Perl `Archive::Tar` reading a crafted file | Module not in the image | None | None |
| CVE-2026-16742 | libsystemd0, libudev1 (257.13-1~deb13u1) | The `systemd-homed` service | Service not in the image | None | None |

## What limits exposure

The process runs as user 10001. On `main`, no program in the image can change user. The Compose file also drops all capabilities, forbids gaining privileges and mounts the filesystem read-only. **If you run the image another way, apply the same settings.**

## Alternative base

`python:3.12-alpine` was scanned the same day. It had HIGH findings in krb5, OpenSSL and BusyBox, mostly with fixes waiting for a rebuilt image. It is not a clear improvement, so the Debian base stays.

## Reproduce

Download `trivy-linux-amd64.json` from the [release](https://github.com/mangopep/Agentic-Research-Engine/releases/tag/v0.1.0), or scan again:

```sh
make scan
```
