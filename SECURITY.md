# Security Policy

## 📦 Project
Password Manager Backend & ML Dark Web Monitoring Platform

## 🛡 Supported Versions
Only the **latest main branch** is supported.

| Component | Status |
|---------|-------|
| Django Backend | ✅ Supported |
| ML Dark Web Engine | ✅ Supported |
| Docker Production Image (`docker/backend/Dockerfile`) | ✅ Supported |
| Legacy Python (<3.12) | ❌ Not Supported |

---

## 🔐 Dependency Security

### Vulnerability Scanning
We use:
- `pip-audit`
- `safety`

Scans are required:
- Before production releases
- During CI/CD builds
- After dependency upgrades

### Docker Build Context
`.dockerignore` (repo root) and `frontend/.dockerignore` keep local files out of images: `.env` files, private keys, local databases, logs, and virtualenvs. Without them, `COPY password_manager/ .` would bake a developer's `password_manager/.env` into a locally built image, and `load_dotenv()` would load it. Each build context needs its own file, so a new context needs one too.

---

## ⚠️ Accepted & Tracked Risks

### 1️⃣ `ecdsa` – CVE-2024-23342
- **Source:** Indirect dependency via `sendgrid`
- **Severity:** Low
- **Impact:** No direct cryptographic operations performed by application
- **Mitigation:** Monitored upstream, isolated usage
- **Status:** Accepted risk (no upstream fix available)

### 2️⃣ PyTorch packages (`torch`, `torchvision`)
- **Issue:** Cannot be audited via PyPI (CPU wheels)
- **Mitigation:** Installed from official PyTorch distribution
- **Status:** Accepted

### 3️⃣ `protobuf` – Recursion Depth DoS (CVE-2024-7254)
- **Source:** Direct dependency (`protobuf` <= 6.33.4)
- **Severity:** Medium (DoS)
- **Issue:** Recursion depth bypass in `google.protobuf.json_format.ParseDict()` allows stack exhaustion via deeply nested `Any` messages.
- **Mitigation:** Input validation on nested structures; monitored for upstream patch.
- **Status:** Accepted risk (Waiting for upstream patch)

### 4️⃣ `ecdsa` – Minerva Timing Attack (CVE-2024-23342)
- **Source:** Indirect dependency via `sendgrid`
- **Severity:** High (Potential Key Leak)
- **Issue:** `ecdsa.SigningKey.sign_digest()` is vulnerable to timing attacks on P-256 curve, potentially leaking nonces.
- **Mitigation:** We do not perform P-256 signing operations directly; dependency usage is limited to non-signing contexts or verified safe paths.
- **Status:** Accepted risk (Upstream considers side-channel out of scope). sendgrid uses ecdsa only to verify Event Webhook signatures with a public key, which holds no secret, and nothing here calls that helper. Suppression (PYSEC-2026-1325) renewed 2026-12-22 to 2027-02-26 in `password_manager/pip-audit-ignores.txt`; removing the unused sendgrid, with the direct ecdsa requirements and pins, is tracked in issue #626.

### 5️⃣ `nltk` – Model-Artifact Path Traversal (CVE-2026-81726) — RESOLVED 2026-10-24
- **Advisory:** GHSA-8mgp-746c-j5xp / PYSEC-2026-3740, affecting every nltk release up to 3.10.3.
- **Resolution:** nltk 3.10.4 fixes it; every nltk floor and pin now names 3.10.4, and the suppression was removed from `password_manager/pip-audit-ignores.txt` instead of renewed. Verified with pip-audit (no suppressions) on python:3.12-slim against the `requirements.txt` CI audits.

### 6️⃣ `Twisted` – IMAP LIST Wildcard ReDoS (CVE-2026-106454) — RESOLVED 2026-11-01
- **Advisory:** GHSA-8pqf-f4m5-798g, `twisted.mail.imap4.wildcardToRegexp()` ReDoS (unreachable here: no IMAP service).
- **Resolution:** Twisted 26.10.0 (stable, 2026-10-30) fixes it; every Twisted floor and pin now names 26.10.0, and the suppression was removed from `password_manager/pip-audit-ignores.txt` instead of renewed. PyPI's vulnerability feed lists none for 26.10.0.

### 7️⃣ `Twisted` – 2026-10-23 batch — RESOLVED 2026-11-01
- **Advisories:** CVE-2026-115778 (conch telnet), CVE-2026-115774 (mail IMAP4), CVE-2026-115775 (words XML stream), CVE-2026-115776 (words IRC), CVE-2026-115877 (`twisted.web.http` bare CR/LF in header values, request smuggling) and CVE-2026-83813 (`twisted.names` DNS client accepts an answer from any source address).
- **Resolution:** Fixed in Twisted 26.10.0, the stable release after 26.10.0rc1; the same bump and removal as entry 6.

### 8️⃣ `filelock` – lock-file handling — RESOLVED 2026-12-20
- **Advisories:** the 13 of 2026-10 (CVE-2026-1129xx, fixed in 4.2.1) and 27 published since (CVE-2026-1443xx / -1444xx, fixed in 4.3.0 or earlier).
- **Resolution:** `safety` requires `filelock<4.0`, so it left the runtime requirements; `ci.yml`, `backend-ci.yml` and `security-multi-scanner.yml` install it in its own environment through `pipx`; `security.yml` still installs it with `pip`, in a job that ships nothing. Every `filelock` floor and pin is past 4.3.0, and the suppressions were removed from `password_manager/pip-audit-ignores.txt` instead of renewed.

---

## 🚨 Reporting a Vulnerability

Please report security issues privately.

**DO NOT** open public GitHub issues for vulnerabilities.

📧 Contact: `security@yourcompany.com`

Include:
- Description
- Reproduction steps
- Impact assessment
- Suggested mitigation (if known)

---

## 🔑 Cryptographic Standards

| Purpose | Library |
|------|--------|
| Password Hashing | Argon2 |
| JWT | PyJWT + SimpleJWT |
| Encryption | cryptography / pycryptodome |
| Post-Quantum (Docker) | liboqs / pqcrypto |
| TLS | OpenSSL (system) |

---

## 🧪 Security Testing

- Rate limiting enforced
- Brute-force protection enabled
- MFA supported
- Token rotation enforced
- HTTPS required in production

---

## 📜 Compliance Alignment
- OWASP ASVS (Level 2)
- OWASP Top 10
- NIST SP 800-53 (partial)
- SLSA Level 2 (dependencies)

