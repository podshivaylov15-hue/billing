# FreeRADIUS + PostgreSQL preparation

FreeRADIUS and its PostgreSQL module are installed by the installer. Standard SQL tables (`radcheck`, `radreply`, `radgroupcheck`, `radgroupreply`, `radusergroup`, `radacct`, `radpostauth`, `nas`) are created in the separate `ispbilling` database.

The service is intentionally disabled after installation. The CCR2116 is not added as a RADIUS client yet, and there is no shared secret in this package. Do not enable RADIUS or change live PPPoE settings until the router's current configuration has been reviewed.

Later integration checklist:
1. Confirm FreeRADIUS version and configuration paths with `freeradius -v` and `freeradius -XC`.
2. Configure the SQL module for PostgreSQL at `127.0.0.1`, database `ispbilling`, user `ispbilling`.
3. Use the FreeRADIUS package's matching PostgreSQL query configuration for the installed version.
4. Create a dedicated random RADIUS shared secret and add `203.0.113.1` (CCR2116 NAS address) to the clients list.
5. Restrict UDP 1812/1813 to the router's actual source IP/routing path only.
6. Run `freeradius -X` in a maintenance window and test a single test PPPoE account.
7. Validate accounting updates and Disconnect/CoA support with the exact RouterOS version.

The billing app does not yet write subscriber passwords into `radcheck`. This must be designed with the required PPP authentication method before production. Never store PPPoE passwords in plain text.
