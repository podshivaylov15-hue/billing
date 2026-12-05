# Security and production readiness

This initial build is intended for controlled pilot testing. It is not yet certified for a live ISP network.

- The requested HTTP listener is bound only to `203.0.113.10:8080`.
- The session cookie is signed, HttpOnly and SameSite=Strict. On HTTP the cookie cannot be marked Secure; use the optional IP TLS helper before routine use over the public internet.
- Passwords use scrypt. The initial administrator password is not stored in `.env`.
- All state-changing browser API requests require a session CSRF token.
- Roles are admin/operator/cashier; sensitive staff/router/pool/audit functions are admin-restricted.
- PostgreSQL is accessed locally at 127.0.0.1. The installer does not change the global PostgreSQL listener or HBA rules because the host has other databases.
- The installer does not turn on UFW, alter iptables, expose RADIUS ports or change the router.
- The service runs as an unprivileged `ispbilling` OS user with read-only application files.
- PostgreSQL backups are stored under `/var/backups/ispbilling` and rotated after 14 days. Copy backups off the server as well.

Before production: patch/migrate the host OS, enable and verify HTTPS, restrict the management panel by VPN or trusted source IPs, configure firewall policy without disrupting existing services, rotate any payment secrets shown in screenshots, add centralized monitoring, test restore, test transaction cancellation, and complete RADIUS/MikroTik acceptance tests.
