# Security

## Reporting a problem

Please report security problems **privately** through GitHub's security advisories: on the repository's
**Security** tab, choose **Report a vulnerability**. Don't open a public issue for them. Say which version you run
(the web page's footer shows it) and how to reproduce the problem.

## Running the Bridge safely

- **The web page has no login.** Anyone who can reach port 8000 can add, change and remove cameras, and see their
  stream addresses. Keep the Bridge on a network you trust, and never forward its ports to the internet.
- The Bridge stores camera passwords (in go2rtc's config) and Protect's adoption token on the `/data` volume. Treat
  that volume, and its backups, like a password store.
- The Bridge talks to Protect with a self-signed certificate it makes on first start, as UniFi cameras do.
